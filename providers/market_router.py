"""
Market Router for unified tools.
Routes requests to appropriate providers based on market type.
Uses BorsaApiClient as the underlying service layer.

NOTE: This module returns raw dicts, not Pydantic models, to avoid validation overhead.
"""
import asyncio
import ipaddress
import json
import socket
import unicodedata
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple, Union
from urllib.parse import urlparse
import logging

from borsapy.exceptions import DataNotAvailableError

from models.unified_base import (
    MarketType, StatementType, PeriodType, DataType, RatioSetType, ExchangeType,
    resolve_market,
)
from providers.blocking import run_blocking
from providers.canonical_series import FX_ASSET_NAMES, resolve_fx_asset
from providers.volume_sanitizer import (
    NO_VOLUME_WARNING, sanitize_series_volume, sanitize_volume
)

logger = logging.getLogger(__name__)

# Coinbase's Advanced Trade API rejects any request for more than 350 candles,
# whatever the granularity. Verified live: 350 -> OK, 351 -> HTTP 400
# ("number of candles requested should be less than 350").
COINBASE_MAX_CANDLES = 350

# `get_news` documents `news_id` as accepting a URL, and that URL is handed
# straight to `httpx.get()`. Without an allow-list the tool is a blind SSRF
# primitive: any http(s) host (cloud metadata, internal services, localhost) can
# be fetched server-side. Keep detail URLs on the two legitimate hosts.
ALLOWED_NEWS_HOSTS = frozenset({
    "finans.mynet.com", "mynet.com", "kap.org.tr", "www.kap.org.tr",
})


async def validate_news_url(url: str) -> str:
    """Reject news-detail URLs that leave the KAP/Mynet allow-list.

    Also blocks hosts that resolve into private/loopback/link-local ranges so a
    future allow-list entry cannot be pointed at internal infrastructure.
    """
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"news_id URL scheme not allowed: {parsed.scheme!r}")

    host = (parsed.hostname or "").lower()
    if host not in ALLOWED_NEWS_HOSTS:
        raise ValueError(f"news_id host not allowed: {host!r}")

    try:
        infos = await asyncio.to_thread(socket.getaddrinfo, host, None)
    except socket.gaierror as exc:
        raise ValueError(f"news_id host did not resolve: {host!r}") from exc

    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if (ip.is_private or ip.is_loopback or ip.is_link_local
                or ip.is_reserved or ip.is_multicast or ip.is_unspecified):
            raise ValueError(f"news_id host resolves to a blocked address: {ip}")

    return url


def parse_tcmb_number(value: Optional[str]) -> Optional[float]:
    """Parse a number from TCMB's calculator API.

    TCMB serves invariant-culture numbers ('601.31', '2,684.55000'), but an
    earlier implementation assumed the Turkish convention (dot groups thousands,
    comma is decimal) and stripped the decimal point -- inflating every value by
    ~100x, so the tool claimed 100 TL in 2020-01 was worth 60,131 TL in 2024-12.

    Resolving by the LAST separator is correct under either convention: whichever
    of ',' or '.' appears last is the decimal point.

    Raises ValueError on an unparseable string rather than defaulting to 0.0,
    which would read as "inflation was zero".
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None

    last_comma = text.rfind(',')
    last_dot = text.rfind('.')

    if last_comma > last_dot:          # Turkish: 2.684,55
        text = text.replace('.', '').replace(',', '.')
    else:                              # Invariant: 2,684.55 (and plain '601.31')
        text = text.replace(',', '')

    try:
        return float(text)
    except ValueError as e:
        raise ValueError(f"Could not parse TCMB number {value!r}: {e}") from e


def fold_text(text: str) -> str:
    """Case- and accent-insensitive form, so 'altin', 'Altın' and 'ALTIN' all match."""
    lowered = str(text).replace("İ", "i").replace("I", "i").lower().replace("ı", "i")
    decomposed = unicodedata.normalize("NFKD", lowered)
    return "".join(c for c in decomposed if not unicodedata.combining(c)).strip()


async def _nothing() -> None:
    """An awaitable that yields nothing, for optional members of a gather()."""
    return None


class MarketRouter:
    """Routes unified tool requests to appropriate market-specific providers."""

    def __init__(self):
        """Initialize the market router with borsa_client as the underlying service layer."""
        from borsa_client import BorsaApiClient
        self._client = BorsaApiClient()

    # --- Helper Methods ---

    def _create_metadata(
        self,
        market: MarketType,
        symbols: Union[str, List[str]],
        source: str,
        successful: int = 1,
        failed: int = 0,
        warnings: List[str] = None
    ) -> Dict[str, Any]:
        """Create unified metadata for responses as raw dict (no Pydantic validation)."""
        if isinstance(symbols, str):
            symbols = [symbols]
        return {
            "market": market.value if hasattr(market, 'value') else str(market),
            "symbols": symbols,
            "timestamp": datetime.now().isoformat(),
            "source": source,
            "successful_count": successful,
            "failed_count": failed,
            "warnings": warnings or []
        }

    def _get_ticker_with_suffix(self, symbol: str, market: MarketType) -> str:
        """Get ticker with appropriate suffix for market."""
        symbol = symbol.upper()
        if market == MarketType.BIST and not symbol.endswith('.IS'):
            return f"{symbol}.IS"
        return symbol

    # --- Symbol Search ---

    async def search_symbol(
        self,
        query: str,
        market: MarketType,
        limit: int = 10
    ) -> Dict[str, Any]:
        """Search for symbols across markets. Returns raw dict (no Pydantic validation)."""
        matches: List[Dict[str, Any]] = []
        warnings: List[str] = []
        source = "unknown"

        if market == MarketType.BIST:
            source = "kap"
            result = await self._client.search_companies_from_kap(query)
            if result and result.sonuclar:
                for company in result.sonuclar[:limit]:
                    matches.append({
                        "symbol": company.ticker_kodu,
                        "name": company.sirket_adi,
                        "market": "bist",
                        "asset_type": "stock",
                        "exchange": "BIST"
                    })
            try:
                indices = await self._search_bist_indices(query, limit)
            except Exception as e:
                logger.warning(f"BIST index search failed: {e}")
                warnings.append(f"BIST indices could not be searched: {e}")
            else:
                matches = (matches + indices)[:limit]

        elif market == MarketType.US:
            source = "yfinance"
            matches = await self._search_us(query, limit)

        elif market == MarketType.FUND:
            source = "tefas"
            result = await self._client.search_funds(query, limit=limit)
            if result and result.sonuclar:
                for fund in result.sonuclar[:limit]:
                    matches.append({
                        "symbol": fund.fon_kodu,
                        "name": fund.fon_adi,
                        "market": "fund",
                        "asset_type": "mutual_fund",
                        "currency": "TRY"
                    })

        elif market == MarketType.FX:
            source = "canlidoviz"
            matches = self._search_fx(query, limit)

        elif market in (MarketType.CRYPTO, MarketType.CRYPTO_TR, MarketType.CRYPTO_GLOBAL):
            matches, source, warnings = await self._search_crypto(query, market, limit)

        else:
            raise ValueError(
                f"search_symbol does not serve market '{market.value}'. "
                "Supported: bist, us, crypto, fx, fund."
            )

        if not matches and not warnings:
            warnings.append(
                f"No {market.value} symbol matches '{query}'. Try a shorter fragment, "
                "the ticker itself, or another market."
            )

        return {
            "metadata": self._create_metadata(market, query, source),
            "matches": matches,
            "total_count": len(matches),
            "warnings": warnings,
        }

    @staticmethod
    async def _search_bist_indices(query: str, limit: int) -> List[Dict[str, Any]]:
        """BIST indices whose code or (unaccented, upper-case) name contains the query."""
        import borsapy as bp

        wanted = query.translate(str.maketrans("çğıöşüÇĞİÖŞÜ", "cgiosuCGIOSU")).upper().strip()
        return [
            {
                "symbol": index["symbol"], "name": index["name"], "market": "bist",
                "asset_type": "index", "exchange": "BIST",
            }
            for index in await run_blocking(bp.all_indices)
            if wanted in index["symbol"] or wanted in index["name"]
        ][:limit]

    async def _search_us(self, query: str, limit: int) -> List[Dict[str, Any]]:
        """US stocks and ETFs by ticker or company name, via Yahoo's own search.

        This used to validate the query as a ticker, so "Apple" found nothing, and then
        read keys the validator never returned, so "AAPL" found nothing either.
        """
        import yfinance as yf

        # Yahoo ranks futures, options and foreign listings alongside US equities, so
        # over-ask and filter rather than returning a short list.
        search = await run_blocking(
            lambda: yf.Search(query, max_results=max(limit * 3, 20), news_count=0).quotes
        )
        matches = []
        for q in search or []:
            symbol = str(q.get("symbol") or "")
            if q.get("quoteType") not in ("EQUITY", "ETF", "MUTUALFUND", "INDEX"):
                continue
            # A dot suffix is a foreign listing (AAPL.MX); US share classes use a dash.
            if not symbol or "." in symbol:
                continue
            matches.append({
                "symbol": symbol,
                "name": q.get("longname") or q.get("shortname") or symbol,
                "market": "us",
                "asset_type": str(q.get("quoteType")).lower(),
                "sector": q.get("sector"),
                "industry": q.get("industry"),
                "exchange": q.get("exchDisp") or q.get("exchange"),
            })
            if len(matches) >= limit:
                break
        return matches

    @staticmethod
    def _search_fx(query: str, limit: int) -> List[Dict[str, Any]]:
        """Currencies, metals and commodities, by code or by Turkish/English name."""
        needle = fold_text(query)
        matches = []
        for symbol, names in FX_ASSET_NAMES.items():
            haystack = fold_text(" ".join((symbol, *names)))
            if needle in haystack:
                matches.append({
                    "symbol": symbol,
                    "name": " / ".join(names[:2]),
                    "market": "fx",
                    "asset_type": "fx",
                    "currency": resolve_fx_asset(symbol).currency,
                })
        return matches[:limit]

    async def _search_crypto(self, query: str, market: MarketType, limit: int) -> tuple:
        """Search BtcTurk and Coinbase pairs; market='crypto' covers both."""
        wanted = fold_text(query).replace("-", "").replace("/", "")
        want_tr = market in (MarketType.CRYPTO, MarketType.CRYPTO_TR)
        want_global = market in (MarketType.CRYPTO, MarketType.CRYPTO_GLOBAL)

        btcturk, coinbase = await asyncio.gather(
            self._client.get_kripto_exchange_info() if want_tr else _nothing(),
            self._client.get_coinbase_exchange_info() if want_global else _nothing(),
        )

        warnings: List[str] = []
        for venue, asked, result in (
            ("BtcTurk", want_tr, btcturk), ("Coinbase", want_global, coinbase)
        ):
            error = getattr(result, "error_message", None)
            if asked and error:
                warnings.append(f"{venue} could not be searched: {error}")

        # Coinbase publishes coin names ("Bitcoin"); BtcTurk only publishes codes. Use
        # the names to find BtcTurk's pairs too.
        coin_names = {
            p.base_currency_id: p.base_name
            for p in (getattr(coinbase, "trading_pairs", None) or [])
            if p.base_currency_id
        }

        def rank(code: Optional[str], name: Optional[str], pair: str) -> Optional[int]:
            code_f, name_f = fold_text(code or ""), fold_text(name or "")
            pair_f = fold_text(pair).replace("-", "")
            if wanted in (code_f, name_f, pair_f):
                return 0
            if code_f.startswith(wanted) or name_f.startswith(wanted):
                return 1
            if wanted in pair_f or wanted in name_f:
                return 2
            return None

        found = []
        for pair in (getattr(btcturk, "trading_pairs", None) or []):
            symbol = pair.symbol or pair.name or ""
            name = coin_names.get(pair.numerator)
            score = rank(pair.numerator, name, symbol)
            if symbol and score is not None:
                found.append((score, 0, {
                    "symbol": symbol,
                    "name": name or pair.numerator or symbol,
                    "market": "crypto",
                    "asset_type": "crypto",
                    "exchange": "btcturk",
                    "currency": pair.denominator,
                }))
        for product in (getattr(coinbase, "trading_pairs", None) or []):
            symbol = product.product_id or ""
            score = rank(product.base_currency_id, product.base_name, symbol)
            if symbol and score is not None:
                found.append((score, 1, {
                    "symbol": symbol,
                    "name": product.base_name or symbol,
                    "market": "crypto",
                    "asset_type": "crypto",
                    "exchange": "coinbase",
                    "currency": product.quote_currency_id,
                }))
        found.sort(key=lambda f: f[0])

        if want_tr and want_global:
            # Alternate the venues, or one exchange's long tail fills the whole page.
            by_venue = [[f for f in found if f[1] == v] for v in (0, 1)]
            mixed = []
            for i in range(max((len(v) for v in by_venue), default=0)):
                mixed.extend(v[i] for v in by_venue if i < len(v))
            found = sorted(mixed, key=lambda f: f[0])

        source = {
            (True, True): "btcturk+coinbase", (True, False): "btcturk",
        }.get((want_tr, want_global), "coinbase")
        return [f[2] for f in found[:limit]], source, warnings

    # --- Company Profile ---

    async def get_profile(
        self,
        symbol: Union[str, List[str]],
        market: MarketType
    ) -> Dict[str, Any]:
        """Get company profile. Returns raw dict (no Pydantic validation)."""
        if isinstance(symbol, list):
            if len(symbol) == 1:
                symbol = symbol[0]
            else:
                return await self._fan_out_multi(
                    symbol, market, "yfinance",
                    lambda s: self._get_profile_single(s, market),
                )
        return await self._get_profile_single(symbol, market, with_metadata=True)

    async def _get_profile_single(
        self,
        symbol: str,
        market: MarketType,
        with_metadata: bool = False,
    ) -> Dict[str, Any]:
        """One symbol's profile."""
        profile = None
        source = "unknown"

        if market == MarketType.BIST:
            source = "yfinance"
            ticker = self._get_ticker_with_suffix(symbol, market)
            result = await self._client.get_sirket_bilgileri_yfinance(ticker)
            if result and result.get("bilgiler"):
                p = result["bilgiler"]
                code = symbol.upper().removesuffix(".IS")
                name = getattr(p, 'longName', None)
                if not name or name.upper() == code:
                    name = (await self._kap_names()).get(code) or code
                profile = {
                    "symbol": code,
                    "name": name,
                    "market": "bist",
                    "description": getattr(p, 'longBusinessSummary', None),
                    "sector": getattr(p, 'sector', None),
                    "industry": getattr(p, 'industry', None),
                    "country": getattr(p, 'country', None),
                    "website": getattr(p, 'website', None),
                    "employees": getattr(p, 'fullTimeEmployees', None),
                    "market_cap": getattr(p, 'marketCap', None),
                    "currency": getattr(p, 'currency', 'TRY'),
                    "exchange": "BIST",
                    "pe_ratio": getattr(p, 'trailingPE', None),
                    "dividend_yield": getattr(p, 'dividendYield', None),
                    "beta": getattr(p, 'beta', None),
                    "week_52_high": getattr(p, 'fiftyTwoWeekHigh', None),
                    "week_52_low": getattr(p, 'fiftyTwoWeekLow', None)
                }

        elif market == MarketType.US:
            source = "yfinance"
            result = await self._client.get_us_company_profile(symbol)
            if result and result.get("bilgiler"):
                p = result["bilgiler"]
                profile = {
                    "symbol": getattr(p, 'symbol', symbol.upper()),
                    "name": getattr(p, 'longName', None) or symbol.upper(),
                    "market": "us",
                    "description": getattr(p, 'longBusinessSummary', None),
                    "sector": getattr(p, 'sector', None),
                    "industry": getattr(p, 'industry', None),
                    "country": getattr(p, 'country', None),
                    "website": getattr(p, 'website', None),
                    "employees": getattr(p, 'fullTimeEmployees', None),
                    "market_cap": getattr(p, 'marketCap', None),
                    "currency": getattr(p, 'currency', 'USD'),
                    "exchange": "US",
                    "pe_ratio": getattr(p, 'trailingPE', None),
                    "dividend_yield": getattr(p, 'dividendYield', None),
                    "beta": getattr(p, 'beta', None),
                    "week_52_high": getattr(p, 'fiftyTwoWeekHigh', None),
                    "week_52_low": getattr(p, 'fiftyTwoWeekLow', None)
                }

        elif market == MarketType.FUND:
            source = "tefas"
            result = await self._client.get_fund_detail(symbol)
            if result:
                # FonDetayBilgisi has flat structure (fon_kodu, fon_adi, etc.)
                profile = {
                    "symbol": result.fon_kodu or symbol,
                    "name": result.fon_adi or symbol,
                    "market": "fund",
                    "description": result.fon_turu,
                    "currency": "TRY",
                    "company": result.kurulus,
                    "manager": result.yonetici,
                    "risk_level": result.risk_degeri,
                    "total_assets": result.toplam_deger,
                    "investor_count": result.yatirimci_sayisi,
                    "price": result.fiyat
                }

        if profile is None:
            # get_profile advertised crypto and fx in its schema and had no branch for
            # either, so it answered with metadata, `successful_count: 1` and nothing
            # else. An empty-but-successful profile tells the model the company exists
            # and has no description (CLAUDE.md #7).
            raise DataNotAvailableError(
                f"No profile for '{symbol}' in market '{market.value}'. "
                "Profiles are served for bist, us and fund."
            )

        if with_metadata:
            return {
                "metadata": self._create_metadata(market, symbol, source),
                "profile": profile,
            }
        return {"symbol": symbol.upper(), "profile": profile}

    # --- Quick Info ---

    async def _kap_names(self) -> Dict[str, str]:
        """BIST ticker -> company name, from KAP's cached list. Empty if KAP is down.

        borsapy has no company names, so BIST rows used to carry the ticker as `name`.
        """
        try:
            companies = await self._client.kap_provider.get_all_companies()
        except Exception as e:
            logger.warning(f"KAP company names unavailable: {e}")
            return {}
        names = {}
        for company in companies or []:
            # KAP lists multi-ticker companies as "ISATR, ISBTR, ISCTR".
            for code in str(company.ticker_kodu or "").split(","):
                if code.strip():
                    names[code.strip().upper()] = company.sirket_adi
        return names

    @staticmethod
    def _quote_row(info: Any, symbol: str, market: MarketType, names: Dict[str, str]) -> Dict[str, Any]:
        """One stock quote. The single, batch, BIST and US paths all build it here."""
        def field(name):
            return getattr(info, name, None)

        price, previous = field("last_price"), field("previous_close")
        code = (field("symbol") or symbol).upper().removesuffix(".IS")
        long_name = field("long_name")
        if not long_name or long_name.upper() == code:
            long_name = names.get(code) or code
        return {
            "symbol": code,
            "name": long_name,
            "market": market.value,
            "currency": field("currency") or ("TRY" if market == MarketType.BIST else "USD"),
            "current_price": price,
            "previous_close": previous,
            "change_percent": (
                round((price / previous - 1) * 100, 2) if price and previous else None
            ),
            "volume": field("volume"),
            "market_cap": field("market_cap"),
            "pe_ratio": field("pe_ratio"),
            "pb_ratio": field("price_to_book"),
            "roe": field("return_on_equity"),
            "dividend_yield": field("dividend_yield"),
            "week_52_high": field("fifty_two_week_high"),
            "week_52_low": field("fifty_two_week_low"),
            "avg_volume": field("average_volume"),
            "beta": field("beta"),
        }

    async def get_quick_info(
        self,
        symbols: Union[str, List[str]],
        market: MarketType
    ) -> Dict[str, Any]:
        """Get quick info for single or multiple symbols. Returns raw dict."""
        is_multi = isinstance(symbols, list)
        symbol_list = symbols if is_multi else [symbols]
        warnings: List[str] = []
        results: List[Dict[str, Any]] = []

        if market == MarketType.BIST:
            single, batch = self._client.get_hizli_bilgi, self._client.get_hizli_bilgi_multi
        else:
            single, batch = self._client.get_us_quick_info, self._client.get_us_quick_info_multi

        async def with_names(request):
            if market != MarketType.BIST:
                return await request, {}
            return await asyncio.gather(request, self._kap_names())

        def as_dict(result):
            if result is None or isinstance(result, dict):
                return result or {}
            return {
                k: getattr(result, k, None)
                for k in ("data", "warnings", "hizli_bilgi", "bilgiler", "error", "error_message")
            }

        def info_of(item):
            item = as_dict(item)
            return item.get("hizli_bilgi") or item.get("bilgiler")

        if is_multi:
            result, names = await with_names(batch(symbol_list))
            result = as_dict(result)
            for item in result.get("data") or []:
                info = info_of(item)
                if info:
                    results.append(self._quote_row(info, "", market, names))
            warnings = list(result.get("warnings") or [])
            if result.get("error"):
                warnings.append(str(result["error"]))
        else:
            result, names = await with_names(single(symbol_list[0]))
            result = as_dict(result)
            info = info_of(result)
            if info:
                results.append(self._quote_row(info, symbol_list[0], market, names))
            elif result.get("error") or result.get("error_message"):
                warnings.append(
                    f"{symbol_list[0]}: {result.get('error') or result.get('error_message')}"
                )

        # A row with no price is not a quote, and counting it as one is how an unknown
        # ticker came back `successful_count: 1`.
        priced = [r for r in results if r["current_price"] is not None]
        for row in results:
            if row["current_price"] is None:
                warnings.append(f"{row['symbol']}: no price published")
        if not priced:
            raise DataNotAvailableError(
                f"No quote for {', '.join(symbol_list)} in market '{market.value}'. "
                + "; ".join(warnings)
            )

        return {
            "metadata": self._create_metadata(
                market, symbol_list, "borsapy" if market == MarketType.BIST else "yfinance",
                successful=len(priced),
                failed=len(symbol_list) - len(priced),
                warnings=warnings
            ),
            "data": priced if is_multi else priced[0]
        }

    # --- Historical Data ---

    async def get_historical_data(
        self,
        symbol: str,
        market: MarketType,
        period: Optional[str] = None,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        interval: str = "1d",
        adjust: bool = True
    ) -> Dict[str, Any]:
        """Get historical OHLCV data. Returns raw dict.

        One adjustment basis across every market (design doc §3.3, "Decision A"):
        **splits adjusted everywhere, dividends nowhere.**

        BIST used to default to raw prices while US returned a split- AND
        dividend-adjusted series. Each was internally consistent; putting them in one
        table was nonsense. BIMAS's 100% bonus issue took the BIST series
        813.00 -> 414.00, so any window spanning 2026-05-14 reported -49% for a
        company that had merely split.

        `adjust=False` is still honoured for BIST when a caller genuinely wants the
        prices printed on the exchange that day — but it is no longer the default,
        because a return computed from it is wrong.
        """
        source = "unknown"
        data_points = []

        bar_interval = None
        raw_count = None

        if market == MarketType.FUND:
            # The schema promised fund history and the router refused it. The series
            # exists — get_fund_price_series — it was simply never wired in. TEFAS is
            # close-only, and its dates are PUBLICATION dates: the NAV they carry is
            # marked to the previous trading day (canonical_series.fund_valuation_date).
            notes = []
            if period and not (start_date or end_date):
                # TEFAS keeps five years and refuses a longer window.
                longest = datetime.now(timezone.utc) - timedelta(days=5 * 365)
                win_start = max(self._resolve_window(period, None, None)[0], longest)
                start_date = win_start.strftime("%Y-%m-%d")
                if period == "max":
                    notes.append("TEFAS serves at most the last five years of prices.")
            raw = await self.get_fund_price_series(symbol, start_date, end_date)
            rows = [
                {
                    "date": r["published_date"],
                    "open": None, "high": None, "low": None,
                    "close": r["close"], "volume": None,
                }
                for r in raw["data"]
            ]
            return {
                "metadata": self._create_metadata(market, symbol, "tefas"),
                "symbol": symbol.upper(),
                "period": period,
                "start_date": start_date,
                "end_date": end_date,
                "data": rows,
                "data_points": len(rows),
                "warnings": notes + [
                    "Fund dates are TEFAS publication dates. The NAV each one carries "
                    "is marked to the close of the previous trading day, so a fund's "
                    "window sits one trading day behind a stock's.",
                    "TEFAS publishes a NAV only — there is no open/high/low or volume.",
                ],
            }

        if market == MarketType.BIST:
            source = "borsapy"
            ticker = self._get_ticker_with_suffix(symbol, market)

            # borsapy's `period` is a BAR COUNT, not a calendar span: period="1y" asks
            # for 365 *trading* bars, and a year holds only ~250 of them — so "1y"
            # came back with roughly 18 calendar months, and "6mo" with 9. borsapy
            # adopted yfinance's period names without yfinance's semantics. Resolve
            # the period to explicit dates ourselves; _clamp_to_window then holds the
            # span to what was asked for.
            if period and period != "max" and not (start_date or end_date):
                win_start, win_end = self._resolve_window(period, None, None)
                if win_start and win_end:
                    start_date = win_start.strftime("%Y-%m-%d")
                    end_date = win_end.strftime("%Y-%m-%d")
                    period = None

            result = await self._client.get_finansal_veri(
                ticker,
                zaman_araligi=period or "1mo",
                start_date=start_date,
                end_date=end_date,
                adjust=adjust
            )
            # get_finansal_veri reports upstream failures as {"error": ...}. Falling
            # through would return an empty-but-successful payload, which reads as
            # "this ticker has no price history".
            if result and result.get("error"):
                raise RuntimeError(result["error"])
            if result and result.get("optimizasyon_uygulandı"):
                raw_count = result.get("ham_veri_sayisi")
            if result and result.get("data"):
                for dp in result["data"]:
                    date_val = dp.get("tarih")
                    date_str = date_val.isoformat() if hasattr(date_val, 'isoformat') else str(date_val)
                    data_points.append({
                        "date": date_str,
                        "open": dp.get("acilis"),
                        "high": dp.get("en_yuksek"),
                        "low": dp.get("en_dusuk"),
                        "close": dp.get("kapanis"),
                        "volume": sanitize_volume(dp.get("hacim")),
                        "adj_close": None
                    })

        elif market == MarketType.US:
            source = "yfinance"
            # auto_adjust=False gives Yahoo's `Close`: split-adjusted but NOT
            # dividend-adjusted — the same basis as BIST's adjusted frame. yfinance
            # 1.1.0 defaults it to True, which folds dividends in and quietly makes
            # the two markets incomparable. The `adjust` flag was accepted here and
            # never forwarded at all.
            result = await self._client.get_us_stock_data(
                symbol,
                period=period or "1mo",
                start_date=start_date,
                end_date=end_date,
                auto_adjust=False,
            )
            if result and result.get("optimizasyon_uygulandı"):
                raw_count = result.get("ham_veri_sayisi")
            if result and result.get("data_points"):
                for dp in result["data_points"]:
                    date_val = dp.get("date")
                    date_str = date_val.isoformat() if hasattr(date_val, 'isoformat') else str(date_val)
                    data_points.append({
                        "date": date_str,
                        "open": dp.get("open") or 0.0,
                        "high": dp.get("high") or 0.0,
                        "low": dp.get("low") or 0.0,
                        "close": dp.get("close") or 0.0,
                        "volume": dp.get("volume"),
                        "adj_close": dp.get("adj_close")
                    })

        elif market == MarketType.CRYPTO_TR:
            source = "btcturk"
            # BtcTurk's graph API takes a unix-second window. The requested window
            # used to be dropped here entirely: the call was get_kripto_ohlc(symbol).
            win_start, win_end = self._resolve_window(period, start_date, end_date)
            result = await self._client.get_kripto_ohlc(
                symbol,
                from_time=int(win_start.timestamp()) if win_start else None,
                to_time=int(win_end.timestamp()) if win_end else None,
            )
            if result and result.ohlc_data:
                for dp in result.ohlc_data:
                    data_points.append({
                        "date": dp.time,  # KriptoOHLC uses 'time' not 'timestamp'
                        "open": dp.open,
                        "high": dp.high,
                        "low": dp.low,
                        "close": dp.close,
                        # float, not int: 6.779 BTC is not 6 BTC.
                        "volume": float(dp.volume) if dp.volume is not None else None,
                    })

        elif market == MarketType.CRYPTO_GLOBAL:
            source = "coinbase"
            # Same bug as CRYPTO_TR: the window was never forwarded. Coinbase's
            # Advanced Trade API wants unix seconds as strings — an ISO date earns
            # an HTTP 400 ("Invalid start timestamp") that the provider swallows
            # into an empty candle list.
            win_start, win_end = self._resolve_window(period, start_date, end_date)

            granularity = self._coinbase_granularity(interval)
            windows = self._coinbase_windows(win_start, win_end)[::-1]
            # Newest first and four at a time: fifteen requests at once earn an HTTP 429,
            # and an empty batch means the pair was not listed any earlier.
            for batch in (windows[n:n + 4] for n in range(0, len(windows), 4)):
                results = await asyncio.gather(*(
                    self._client.get_coinbase_ohlc(
                        symbol, start=start, end=end, granularity=granularity
                    )
                    for start, end in batch
                ))
                failed = next((r.error_message for r in results if r.error_message), None)
                if failed:
                    raise RuntimeError(failed)
                candles = [candle for result in results for candle in result.candles]
                if not candles:
                    break
                for dp in candles:
                    data_points.append({
                        "date": dp.start,  # CoinbaseCandle uses 'start' not 'time'
                        "open": dp.open,
                        "high": dp.high,
                        "low": dp.low,
                        "close": dp.close,
                        # float, not int: 6.779 BTC is not 6 BTC.
                        "volume": float(dp.volume) if dp.volume is not None else None,
                    })
            # Coinbase returns candles newest-first; every other market here ascends.
            # Normalize rather than propagate the inconsistency — data[-1] must mean
            # the same thing in every market (CLAUDE.md #6).
            data_points.sort(key=lambda row: str(row["date"]))

        elif market == MarketType.FX:
            import borsapy as bp
            from providers.canonical_series import resolve_fx_asset
            source = "borsapy"
            # borsapy answers a period it does not know ("ytd") with one month.
            if period and period != "max" and not (start_date or end_date):
                start_date = self._resolve_window(period, None, None)[0].strftime("%Y-%m-%d")
            try:
                # Resolve through the same registry get_fx_data uses. This branch used
                # to pass the symbol straight to bp.FX(), so `XPT-USD` returned the
                # USD platinum ounce here and the TRY platinum gram there — two assets,
                # two currencies, one name. `gumus` and `ons` had no historical path
                # at all because only the other tool applied the mapping.
                spec = resolve_fx_asset(symbol)
                if symbol.upper() == "WTI":
                    import yfinance as yf
                    source = "yfinance"
                    asset = yf.Ticker(spec.provider_symbol)
                else:
                    asset = bp.FX(spec.provider_symbol)
                window = {"start": start_date, "end": end_date} if start_date or end_date \
                    else {"period": period or "1mo"}
                if source == "yfinance" and end_date:   # Yahoo leaves the end day out
                    window["end"] = (
                        datetime.fromisoformat(end_date) + timedelta(days=1)
                    ).strftime("%Y-%m-%d")
                hist = await run_blocking(asset.history, **window)
                if hist is not None and len(hist) > 0:
                    for idx, row in hist.iterrows():
                        date_str = idx.strftime('%Y-%m-%d') if hasattr(idx, 'strftime') else str(idx)
                        data_points.append({
                            "date": date_str,
                            "open": row.get('Open'),
                            "high": row.get('High'),
                            "low": row.get('Low'),
                            "close": row.get('Close'),
                            "volume": None
                        })
            except Exception as e:
                raise DataNotAvailableError(f"No price history for '{symbol}': {e}") from e

        # Forwarding the window to the provider is not enough: BtcTurk's graph API is
        # handed from/to and still answers with a superset (a 07-01..07-10 request came
        # back 06-30..07-12). Clamp to what was actually asked for. Providers that do
        # honour the window are unaffected.
        if start_date or end_date:
            data_points = self._clamp_to_window(data_points, start_date, end_date)

        # A feed that publishes no volume for a symbol says so by omission, and
        # an upstream may fill the gap with 0. Forwarding that turned the silence
        # about XHOLD into "nothing traded in the holding sector for a month" (#14).
        volume_published = sanitize_series_volume(data_points)

        if not data_points:
            # An empty-but-successful payload tells the model "this asset exists and
            # has no history here", which is a far stronger claim than "the fetch
            # failed" — and it is usually the false one. See CLAUDE.md #7. Coinbase's
            # HTTP 400 used to arrive here as a cheerful empty series.
            window = (
                f"{start_date or 'start'}..{end_date or 'now'}"
                if (start_date or end_date) else (period or "default period")
            )
            raise DataNotAvailableError(
                f"No historical data for '{symbol}' ({market.value}) over {window}"
            )

        result_dict = {
            "metadata": self._create_metadata(market, symbol, source),
            # FX asset names are genuinely lower-case (gram-altin, ons-altin); upper-
            # casing them is lossy. Tickers are upper-case by convention.
            "symbol": symbol if market == MarketType.FX else symbol.upper(),
            "period": period,
            "start_date": start_date,
            "end_date": end_date,
            "data": data_points,
            "data_points": len(data_points)
        }

        warnings: List[str] = []

        # Ranges longer than a month are resampled to weekly/monthly bars to bound
        # response size. Without saying so, rows spaced 7 or 30 days apart look like
        # daily candles with gaps, and any indicator computed off them is wrong.
        if raw_count and len(data_points) < raw_count:
            bar_interval = self._infer_bar_interval(data_points)
            result_dict["bar_interval"] = bar_interval
            warnings.append(
                f"Resampled from {raw_count} daily bars to {len(data_points)} "
                f"{bar_interval} bars to bound response size. These are NOT daily "
                f"candles. For daily bars, request a period of 1mo or shorter, or pass "
                f"an explicit start_date/end_date range."
            )

        # Only for markets that have a volume series at all — FX and funds legitimately
        # have none, and already say so in their own words.
        if not volume_published and market not in (MarketType.FX, MarketType.FUND):
            warnings.append(NO_VOLUME_WARNING)

        if warnings:
            result_dict["warnings"] = warnings

        return result_dict

    @staticmethod
    def _clamp_to_window(
        rows: List[Dict[str, Any]],
        start_date: Optional[str],
        end_date: Optional[str],
    ) -> List[Dict[str, Any]]:
        """Drop rows outside [start_date, end_date]. Both bounds are inclusive.

        Row dates may carry a time component or a timezone; only the date part is
        compared. A row whose date cannot be parsed is kept, so a format change
        upstream degrades to "too much data" rather than to silence.
        """
        def in_window(row: Dict[str, Any]) -> bool:
            raw = str(row.get("date", ""))[:10]
            if len(raw) != 10:
                return True
            if start_date and raw < start_date:
                return False
            if end_date and raw > end_date:
                return False
            return True

        return [row for row in rows if in_window(row)]

    # Calendar spans for the period vocabulary, used to turn a period into an explicit
    # window for providers that take dates (the crypto exchanges) or that misread the
    # period keyword (borsapy treats it as a bar count).
    #
    # These MUST match yfinance_provider's own period->days map, because both feed
    # TokenOptimizer, whose weekly/monthly threshold sits exactly at 180 days. A "6mo"
    # of 183 here against 180 there put the two markets on opposite sides of it: BIST
    # answered with 7 monthly bars and US with 26 weekly ones, for the same request.
    _PERIOD_DAYS = {
        "1d": 1, "5d": 5, "1mo": 30, "3mo": 90, "6mo": 180,
        "1y": 365, "2y": 730, "5y": 1825,
    }

    @staticmethod
    def _resolve_window(
        period: Optional[str],
        start_date: Optional[str],
        end_date: Optional[str],
    ) -> Tuple[Optional[datetime], Optional[datetime]]:
        """Resolve (period | start/end) into an explicit datetime window.

        Explicit dates win. A period is measured back from now. Returns (None, None)
        when neither is given, letting the provider apply its own default.
        """
        # Crypto days are UTC days. Read in the machine's own zone, "2026-01-01" ended at
        # 21:00 UTC the evening before and lost its last candle.
        now = datetime.now(timezone.utc)
        if start_date or end_date:
            start = datetime.fromisoformat(start_date).replace(tzinfo=timezone.utc) if start_date else None
            end = datetime.fromisoformat(end_date).replace(tzinfo=timezone.utc) if end_date else now
            return start, end

        if period == "ytd":
            return datetime(now.year, 1, 1, tzinfo=timezone.utc), now
        if period == "max":
            # Before either exchange's first candle; left to the provider this was a month.
            return datetime(2013, 1, 1, tzinfo=timezone.utc), now
        if period:
            return now - timedelta(days=MarketRouter._PERIOD_DAYS[period]), now

        return None, None

    @staticmethod
    def _coinbase_windows(
        start: Optional[datetime], end: Optional[datetime]
    ) -> List[Tuple[Optional[str], Optional[str]]]:
        """The window in unix seconds, cut into requests Coinbase accepts (daily candles).

        Over 350 candles it answers HTTP 400, so a plain one-year request always failed.
        """
        if start is None or end is None:
            return [(str(int(start.timestamp())) if start else None,
                     str(int(end.timestamp())) if end else None)]
        # Both ends count, so a span of 349 days can hold 350 candles.
        step = timedelta(days=COINBASE_MAX_CANDLES - 1)
        windows = []
        while start <= end:
            stop = min(start + step, end)
            windows.append((str(int(start.timestamp())), str(int(stop.timestamp()))))
            start = stop + timedelta(seconds=1)
        return windows

    @staticmethod
    def _coinbase_granularity(interval: str) -> str:
        """Map the interval vocabulary onto Coinbase's granularity keywords."""
        return {
            "1m": "ONE_MINUTE",
            "5m": "FIVE_MINUTE",
            "15m": "FIFTEEN_MINUTE",
            "1h": "ONE_HOUR",
            "6h": "SIX_HOUR",
            "1d": "ONE_DAY",
        }.get(interval, "ONE_DAY")

    @staticmethod
    def _infer_bar_interval(data_points: List[Dict[str, Any]]) -> str:
        """Infer bar spacing from the MEDIAN gap between bars.

        This used to read the final two bars alone. The last bucket of a resampled
        series is almost always partial — a month that is only twelve days old — so a
        monthly series announced itself as `weekly`. `bar_interval` is the single
        field telling the caller these are not daily candles; getting it wrong defeats
        the warning it belongs to.
        """
        if len(data_points) < 2:
            return "unknown"
        try:
            dates = sorted(
                datetime.fromisoformat(str(dp["date"])[:10]) for dp in data_points
            )
        except Exception:
            return "unknown"

        gaps = sorted((dates[i + 1] - dates[i]).days for i in range(len(dates) - 1))
        if not gaps:
            return "unknown"
        gap = gaps[len(gaps) // 2]

        if gap <= 3:
            return "daily"
        if gap <= 10:
            return "weekly"
        if gap <= 45:
            return "monthly"
        return "quarterly"

    # --- Technical Analysis ---

    # Our timeframes (BtcTurk's own) -> Coinbase granularity.
    _CRYPTO_CANDLES = {
        "1m": "ONE_MINUTE", "5m": "FIVE_MINUTE", "15m": "FIFTEEN_MINUTE",
        "30m": "THIRTY_MINUTE", "1h": "ONE_HOUR", "4h": "FOUR_HOUR", "1d": "ONE_DAY",
        "1W": None,
    }

    async def _crypto_indicators(self, symbol: str, market: MarketType, timeframe: str):
        """(price, moving averages, indicators) on the exchange's own candles."""
        granularity = self._CRYPTO_CANDLES[timeframe]
        if market == MarketType.CRYPTO_TR:
            result = await self._client.get_kripto_teknik_analiz(symbol, timeframe)
        elif granularity is None:
            raise ValueError("Coinbase has no weekly candles; use timeframe='1d' or a BtcTurk pair.")
        else:
            result = await self._client.get_coinbase_teknik_analiz(symbol, granularity)
        if result.error_message or not result.teknik_indiktorler:
            raise DataNotAvailableError(
                f"No technical analysis for '{symbol}': {result.error_message or 'no candles returned'}"
            )
        price = result.fiyat_analizi.guncel_fiyat if result.fiyat_analizi else None
        averages = result.hareketli_ortalamalar
        return price, averages.model_dump() if averages else {}, result.teknik_indiktorler.model_dump()

    @staticmethod
    def _technical_signals(
        price: Optional[float], averages: Dict[str, Any], indicators: Dict[str, Any]
    ) -> Dict[str, Optional[str]]:
        """Read the same words off the same numbers in every market."""
        def known(*values):
            return all(v is not None for v in values)

        trend = rsi = macd = band = None
        sma_20, sma_50 = averages.get("sma_20"), averages.get("sma_50")
        if known(price, sma_20, sma_50):
            trend = ("up" if price > sma_20 > sma_50
                     else "down" if price < sma_20 < sma_50 else "sideways")
        if known(indicators["rsi_14"]):
            rsi = ("overbought" if indicators["rsi_14"] >= 70
                   else "oversold" if indicators["rsi_14"] <= 30 else "neutral")
        if known(indicators["macd"], indicators["macd_signal"]):
            macd = "bullish" if indicators["macd"] > indicators["macd_signal"] else "bearish"
        if known(price, indicators["bb_upper"], indicators["bb_lower"]):
            band = ("above_upper" if price > indicators["bb_upper"]
                    else "below_lower" if price < indicators["bb_lower"] else "inside")
        return {"trend": trend, "rsi_signal": rsi, "macd_signal": macd, "bb_signal": band}

    async def get_technical_analysis(
        self,
        symbol: str,
        market: MarketType,
        timeframe: str = "1d",
        include_pivots: bool = False,
    ) -> Dict[str, Any]:
        """Get technical analysis indicators. Returns raw dict."""
        error = None
        if market == MarketType.BIST:
            source, timeframe = "yfinance", "1d"
            raw = await self._client.get_teknik_analiz_yfinance(
                self._get_ticker_with_suffix(symbol, market)
            ) or {}
            error = raw.get("error")
            current_price = (raw.get("fiyat_analizi") or {}).get("guncel_fiyat")
            averages = raw.get("hareketli_ortalamalar") or {}
            ind = raw.get("teknik_indiktorler")
        elif market == MarketType.US:
            source, timeframe = "yfinance", "1d"
            raw = await self._client.get_us_technical_analysis(symbol) or {}
            error = raw.get("error") or raw.get("error_message")
            current_price = raw.get("current_price")
            averages = ind = raw.get("indicators")
        elif market in (MarketType.CRYPTO_TR, MarketType.CRYPTO_GLOBAL):
            source = "btcturk" if market == MarketType.CRYPTO_TR else "coinbase"
            current_price, averages, ind = await self._crypto_indicators(symbol, market, timeframe)
        else:
            raise DataNotAvailableError(
                f"No technical analysis for '{symbol}' in market '{market.value}'. "
                "Indicators are computed for bist, us and crypto."
            )
        if not ind:
            raise DataNotAvailableError(
                f"No technical analysis for '{symbol}': {error or 'no price history returned'}"
            )

        moving_averages = {
            key: averages.get(key)
            for key in ("sma_5", "sma_10", "sma_20", "sma_50", "sma_200", "ema_12", "ema_26")
        }
        indicators = {
            "rsi_14": ind.get("rsi_14"),
            "macd": ind.get("macd"),
            "macd_signal": ind.get("macd_signal"),
            "macd_histogram": ind.get("macd_histogram"),
            "bb_upper": ind.get("bollinger_upper"),
            "bb_middle": ind.get("bollinger_middle"),
            "bb_lower": ind.get("bollinger_lower"),
        }
        result = {
            "metadata": self._create_metadata(market, symbol, source),
            "symbol": symbol.upper(),
            "timeframe": timeframe,
            "current_price": current_price,
            "moving_averages": moving_averages,
            "indicators": indicators,
            "signals": self._technical_signals(current_price, moving_averages, indicators),
        }
        if include_pivots:
            pivots = await self.get_pivot_points(symbol, market)
            if pivots.get("error"):
                result["warnings"] = [f"Pivot points are unavailable: {pivots['error']}"]
            else:
                result["pivots"] = {
                    k: v for k, v in pivots.items() if k not in ("metadata", "error")
                }
        return result

    # --- Pivot Points ---

    async def get_pivot_points(
        self,
        symbol: str,
        market: MarketType
    ) -> Dict[str, Any]:
        """Get pivot points (support/resistance levels). Returns raw dict."""
        source = "yfinance"
        levels = None
        current_price = None
        prev_high = None
        prev_low = None
        prev_close = None
        position = None
        nearest_support = None
        nearest_resistance = None
        error = None

        if market == MarketType.BIST:
            result = await self._client.get_pivot_points(symbol.upper())
            if result:
                error = result.get("error")
                if result.get("mevcut_durum"):
                    md = result["mevcut_durum"]
                    current_price = md.get("mevcut_fiyat")
                    position = md.get("pozisyon")
                    nearest_support = md.get("en_yakin_destek")
                    nearest_resistance = md.get("en_yakin_direnç") or md.get("en_yakin_direnc")
                if result.get("onceki_gun"):
                    og = result["onceki_gun"]
                    prev_high = og.get("yuksek")
                    prev_low = og.get("dusuk")
                    prev_close = og.get("kapanis")
                if result.get("pivot_noktalari"):
                    pn = result["pivot_noktalari"]
                    levels = {
                        "pivot": pn.get("pp"),
                        "r1": pn.get("r1"),
                        "r2": pn.get("r2"),
                        "r3": pn.get("r3"),
                        "s1": pn.get("s1"),
                        "s2": pn.get("s2"),
                        "s3": pn.get("s3")
                    }

        elif market == MarketType.US:
            result = await self._client.get_us_pivot_points(symbol)
            if result:
                current_price = result.get("guncel_fiyat")
                prev_high = result.get("previous_high")
                prev_low = result.get("previous_low")
                prev_close = result.get("previous_close")
                if result.get("pivot_point"):
                    levels = {
                        "pivot": result.get("pivot_point"),
                        "r1": result.get("r1"),
                        "r2": result.get("r2"),
                        "r3": result.get("r3"),
                        "s1": result.get("s1"),
                        "s2": result.get("s2"),
                        "s3": result.get("s3")
                    }
                position = result.get("pozisyon")
                support_level = result.get("en_yakin_destek")
                resist_level = result.get("en_yakin_direnc")
                level_map = {
                    "S1": result.get("s1"), "S2": result.get("s2"), "S3": result.get("s3"),
                    "R1": result.get("r1"), "R2": result.get("r2"), "R3": result.get("r3"),
                    "PP": result.get("pivot_point")
                }
                nearest_support = level_map.get(support_level) if isinstance(support_level, str) else support_level
                nearest_resistance = level_map.get(resist_level) if isinstance(resist_level, str) else resist_level

        return {
            "metadata": self._create_metadata(market, symbol, source),
            "symbol": symbol.upper(),
            "current_price": current_price,
            "previous_high": prev_high,
            "previous_low": prev_low,
            "previous_close": prev_close,
            "levels": levels,
            "position": position,
            "nearest_support": nearest_support,
            "nearest_resistance": nearest_resistance,
            "error": error
        }

    # --- Analyst Data ---

    def _derive_consensus(self, summary: Dict[str, Any]) -> Optional[str]:
        """Derive consensus from buy/hold/sell counts."""
        if not summary:
            return None
        buy = (summary.get("strong_buy", 0) or 0) + (summary.get("buy", 0) or 0)
        hold = summary.get("hold", 0) or 0
        sell = (summary.get("sell", 0) or 0) + (summary.get("strong_sell", 0) or 0)
        total = buy + hold + sell
        if total == 0:
            return None
        if buy > hold + sell:
            return "Buy"
        elif sell > buy + hold:
            return "Sell"
        else:
            return "Hold"

    async def _bist_last_price(self, symbol: str) -> Optional[float]:
        """Last price of a BIST stock, or None. A missing price must not sink a caller."""
        try:
            result = await self._client.get_hizli_bilgi(symbol)
            return getattr((result or {}).get("hizli_bilgi"), "last_price", None) or None
        except Exception as e:
            logger.warning(f"No last price for {symbol}: {e}")
            return None

    async def _get_analyst_single(self, symbol: str, market: MarketType) -> Dict[str, Any]:
        """Get analyst data for a single symbol."""
        summary = None
        ratings = []
        current_price = None
        upside = None
        mean_target = None
        low_target = None
        high_target = None

        if market == MarketType.BIST:
            ticker = self._get_ticker_with_suffix(symbol, market)
            result = await self._client.get_analist_verileri_yfinance(ticker)
            if result:
                if result.get("fiyat_hedefleri"):
                    fh = result["fiyat_hedefleri"]
                    if fh and len(fh) > 0:
                        mean_target = getattr(fh[0], 'ortalama', None)
                        low_target = getattr(fh[0], 'dusuk', None)
                        high_target = getattr(fh[0], 'yuksek', None)
                        # borsapy reports 0 when it has targets but no price.
                        current_price = getattr(fh[0], 'guncel', None) or None
                if current_price is None and mean_target:
                    current_price = await self._bist_last_price(symbol)
                if result.get("tavsiye_ozeti"):
                    s = result["tavsiye_ozeti"]
                    summary = {
                        "strong_buy": 0,
                        "buy": getattr(s, 'satin_al', 0) or 0,
                        "hold": getattr(s, 'tut', 0) or 0,
                        "sell": getattr(s, 'sat', 0) or 0,
                        "strong_sell": 0,
                        "mean_target": mean_target,
                        "low_target": low_target,
                        "high_target": high_target,
                    }
                    if current_price and mean_target:
                        upside = ((mean_target - current_price) / current_price) * 100
                    summary["consensus"] = self._derive_consensus(summary)

        elif market == MarketType.US:
            result = await self._client.get_us_analyst_ratings(symbol)
            if result:
                if result.get("fiyat_hedefleri"):
                    fh = result["fiyat_hedefleri"]
                    current_price = getattr(fh, 'guncel', None)
                    mean_target = getattr(fh, 'ortalama', None)
                    low_target = getattr(fh, 'dusuk', None)
                    high_target = getattr(fh, 'yuksek', None)
                    if current_price and mean_target:
                        upside = ((mean_target - current_price) / current_price) * 100
                if result.get("tavsiye_ozeti"):
                    s = result["tavsiye_ozeti"]
                    summary = {
                        "strong_buy": 0,
                        "buy": getattr(s, 'satin_al', 0) + getattr(s, 'fazla_agirlik', 0),
                        "hold": getattr(s, 'tut', 0) or 0,
                        "sell": getattr(s, 'sat', 0) + getattr(s, 'dusuk_agirlik', 0),
                        "strong_sell": 0,
                        "mean_target": mean_target,
                        "low_target": low_target,
                        "high_target": high_target,
                    }
                    summary["consensus"] = self._derive_consensus(summary)
                if result.get("tavsiyeler"):
                    for r in result["tavsiyeler"][:10]:
                        date_str = getattr(r, 'tarih', None)
                        if hasattr(date_str, 'isoformat'):
                            date_str = date_str.isoformat()
                        ratings.append({
                            "firm": getattr(r, 'firma', None),
                            "rating": getattr(r, 'guncel_derece', None),
                            "previous_rating": getattr(r, 'onceki_derece', None),
                            "action": getattr(r, 'aksiyon', None),
                            "price_target": getattr(r, 'fiyat_hedefi', None),
                            "date": str(date_str) if date_str else None
                        })

        return {
            "symbol": symbol.upper(),
            "current_price": current_price,
            "summary": summary,
            "ratings": ratings,
            "upside_potential": upside
        }

    async def get_analyst_data(
        self,
        symbols: Union[str, List[str]],
        market: MarketType
    ) -> Dict[str, Any]:
        """Get analyst ratings and recommendations. Returns raw dict."""
        import asyncio
        is_multi = isinstance(symbols, list)
        symbol_list = symbols if is_multi else [symbols]
        source = "yfinance"
        warnings = []

        if not is_multi or len(symbol_list) == 1:
            symbol = symbol_list[0]
            single_result = await self._get_analyst_single(symbol, market)
            single_result["metadata"] = self._create_metadata(market, symbol_list, source, warnings=warnings)
            return single_result

        # Multi-ticker: fetch all in parallel
        tasks = [self._get_analyst_single(s, market) for s in symbol_list]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        data = []
        for i, r in enumerate(results):
            if isinstance(r, Exception):
                warnings.append(f"{symbol_list[i]}: {str(r)}")
            else:
                data.append(r)

        return {
            "metadata": self._create_metadata(market, symbol_list, source, warnings=warnings),
            "tickers": [s.upper() for s in symbol_list],
            "data": data,
            "successful_count": len(data),
            "failed_count": len(symbol_list) - len(data),
            "warnings": warnings
        }

    # --- Multi-ticker fan-out ---

    async def _fan_out_multi(
        self,
        symbol_list: List[str],
        market: MarketType,
        source: str,
        fetch_one,
        warnings: Optional[List[str]] = None
    ) -> Dict[str, Any]:
        """Run a per-symbol fetch in parallel and build the multi-ticker envelope."""
        warnings = warnings if warnings is not None else []
        results = await asyncio.gather(
            *(fetch_one(s) for s in symbol_list), return_exceptions=True
        )
        data = []
        for sym, r in zip(symbol_list, results):
            if isinstance(r, Exception):
                warnings.append(f"{sym}: {r}")
            else:
                data.append(r)
        return {
            "metadata": self._create_metadata(
                market, symbol_list, source,
                successful=len(data),
                failed=len(symbol_list) - len(data),
                warnings=warnings
            ),
            "tickers": [s.upper() for s in symbol_list],
            "data": data,
            "successful_count": len(data),
            "failed_count": len(symbol_list) - len(data),
            "warnings": warnings
        }

    # --- Dividends ---

    async def _get_dividends_single(self, symbol: str, market: MarketType) -> Dict[str, Any]:
        """Dividends and splits for one symbol, oldest first (no metadata).

        The two sources disagree on order (borsapy newest-first, yfinance oldest-first)
        and on what a split "ratio" is, so both are normalised here.
        """
        if market == MarketType.BIST:
            currency = "TRY"
            result = await self._client.get_temettu_ve_aksiyonlar_yfinance(
                self._get_ticker_with_suffix(symbol, market)
            )
        else:
            currency = "USD"
            result = await self._client.get_us_dividends(symbol)
        result = result or {}
        if result.get("error"):
            raise RuntimeError(f"Dividend fetch failed for {symbol.upper()}: {result['error']}")

        def day(value):
            return (value.isoformat() if hasattr(value, "isoformat") else str(value))[:10]

        dividend_history = sorted(
            (
                {"ex_date": day(t.tarih), "amount": t.miktar, "currency": currency}
                for t in result.get("temettuler") or []
            ),
            key=lambda d: d["ex_date"],
        )
        stock_splits = sorted(
            (
                # Shares held after the split per share held before it, in both markets.
                {"date": day(s.tarih), "ratio": round(float(s.oran), 6)}
                for s in result.get("bolunmeler") or []
            ),
            key=lambda d: d["date"],
        )

        annual_dividend = result.get("toplam_temettu_12ay")
        if not annual_dividend:
            year_ago = (datetime.now() - timedelta(days=365)).strftime("%Y-%m-%d")
            annual_dividend = sum(
                d["amount"] for d in dividend_history if d["ex_date"] >= year_ago
            ) or None

        return {
            "symbol": symbol.upper(),
            "annual_dividend": annual_dividend,
            "ex_dividend_date": dividend_history[-1]["ex_date"] if dividend_history else None,
            "dividend_history": dividend_history,
            "stock_splits": stock_splits
        }

    async def get_dividends(
        self,
        symbols: Union[str, List[str]],
        market: MarketType
    ) -> Dict[str, Any]:
        """Get dividend history and information. Returns raw dict."""
        is_multi = isinstance(symbols, list)
        symbol_list = symbols if is_multi else [symbols]
        source = "yfinance"

        if not is_multi or len(symbol_list) == 1:
            single_result = await self._get_dividends_single(symbol_list[0], market)
            return {
                "metadata": self._create_metadata(market, symbol_list, source),
                **single_result
            }

        return await self._fan_out_multi(
            symbol_list, market, source,
            lambda s: self._get_dividends_single(s, market)
        )

    # --- Earnings ---

    async def _get_earnings_single(self, symbol: str, market: MarketType) -> Dict[str, Any]:
        """Get earnings data for a single symbol (no metadata). "_source" is popped by the caller."""
        source = "yfinance"
        next_date = None
        earnings_history = []
        growth_estimates = None

        if market == MarketType.BIST:
            ticker = self._get_ticker_with_suffix(symbol, market)
            result = await self._client.get_kazanc_takvimi_yfinance(ticker)
            if result:
                if result.get("kazanc_takvimi"):
                    cal = result["kazanc_takvimi"]
                    if hasattr(cal, 'gelecek_kazanc_tarihi') and cal.gelecek_kazanc_tarihi:
                        next_date = cal.gelecek_kazanc_tarihi.isoformat() if hasattr(cal.gelecek_kazanc_tarihi, 'isoformat') else str(cal.gelecek_kazanc_tarihi)
                elif result.get("buyume_verileri"):
                    bv = result["buyume_verileri"]
                    if hasattr(bv, 'sonraki_kazanc_tarihi') and bv.sonraki_kazanc_tarihi:
                        next_date = bv.sonraki_kazanc_tarihi.isoformat() if hasattr(bv.sonraki_kazanc_tarihi, 'isoformat') else str(bv.sonraki_kazanc_tarihi)
                if result.get("kazanc_tarihleri"):
                    for e in result["kazanc_tarihleri"]:
                        date_str = e.tarih.isoformat() if hasattr(e.tarih, 'isoformat') else str(e.tarih)
                        earnings_history.append({
                            "date": date_str,
                            "eps_estimate": e.eps_tahmini,
                            "eps_actual": e.rapor_edilen_eps,
                            "surprise_percent": e.surpriz_yuzdesi
                        })
                if result.get("buyume_verileri"):
                    bv = result["buyume_verileri"]
                    growth_estimates = {
                        "annual_earnings_growth": getattr(bv, 'yillik_kazanc_buyumesi', None),
                        "quarterly_earnings_growth": getattr(bv, 'ceyreklik_kazanc_buyumesi', None)
                    }

        elif market == MarketType.US:
            result = await self._client.get_us_earnings(symbol)
            if result:
                if result.get("kazanc_takvimi"):
                    cal = result["kazanc_takvimi"]
                    if hasattr(cal, 'gelecek_kazanc_tarihi') and cal.gelecek_kazanc_tarihi:
                        next_date = cal.gelecek_kazanc_tarihi.isoformat() if hasattr(cal.gelecek_kazanc_tarihi, 'isoformat') else str(cal.gelecek_kazanc_tarihi)
                elif result.get("buyume_verileri"):
                    bv = result["buyume_verileri"]
                    if hasattr(bv, 'sonraki_kazanc_tarihi') and bv.sonraki_kazanc_tarihi:
                        next_date = bv.sonraki_kazanc_tarihi.isoformat() if hasattr(bv.sonraki_kazanc_tarihi, 'isoformat') else str(bv.sonraki_kazanc_tarihi)
                if result.get("kazanc_tarihleri"):
                    for e in result["kazanc_tarihleri"]:
                        date_str = e.tarih.isoformat() if hasattr(e.tarih, 'isoformat') else str(e.tarih)
                        earnings_history.append({
                            "date": date_str,
                            "eps_estimate": e.eps_tahmini,
                            "eps_actual": e.rapor_edilen_eps,
                            "surprise_percent": e.surpriz_yuzdesi
                        })
                if result.get("buyume_verileri"):
                    bv = result["buyume_verileri"]
                    growth_estimates = {
                        "annual_earnings_growth": getattr(bv, 'yillik_kazanc_buyumesi', None),
                        "quarterly_earnings_growth": getattr(bv, 'ceyreklik_kazanc_buyumesi', None)
                    }

        return {
            "_source": source,
            "symbol": symbol.upper(),
            "next_earnings_date": next_date,
            "earnings_history": earnings_history,
            "growth_estimates": growth_estimates,
            # Without this an empty answer reads as "this company has no earnings".
            "_warnings": [] if (next_date or earnings_history) else [
                "Yahoo Finance returned no earnings date or EPS history; the data is "
                "unavailable here, which does not mean the company reports none."
            ]
        }

    async def get_earnings(
        self,
        symbols: Union[str, List[str]],
        market: MarketType
    ) -> Dict[str, Any]:
        """Get earnings calendar and history. Returns raw dict."""
        is_multi = isinstance(symbols, list)
        symbol_list = symbols if is_multi else [symbols]

        if not is_multi or len(symbol_list) == 1:
            single_result = await self._get_earnings_single(symbol_list[0], market)
            source = single_result.pop("_source")
            warnings = single_result.pop("_warnings")
            return {
                "metadata": self._create_metadata(market, symbol_list, source, warnings=warnings),
                **single_result
            }

        warnings = []

        async def fetch_one(sym):
            result = await self._get_earnings_single(sym, market)
            result.pop("_source")
            for w in result.pop("_warnings"):
                warnings.append(f"{sym}: {w}")
            return result

        return await self._fan_out_multi(symbol_list, market, "yfinance", fetch_one, warnings=warnings)

    # --- Financial Statements ---

    async def _get_financial_statements_single(
        self,
        symbol: str,
        market: MarketType,
        statement_type: StatementType,
        period: PeriodType,
        last_n: int = None
    ) -> Dict[str, Any]:
        """Get financial statements for a single symbol (no metadata)."""
        warnings: List[str] = []
        quarterly = period != PeriodType.ANNUAL
        kinds = (
            ["balance", "income", "cashflow"] if statement_type == StatementType.ALL
            else [statement_type.value]
        )

        source, currency, loaded = "yfinance", None, {}
        if market == MarketType.BIST:
            try:
                result = await self._client.bist_statements.load(symbol, quarterly, last_n or 5)
                loaded, currency, source = result["statements"], "TRY", "isyatirim"
                if not result["consolidated"]:
                    warnings.append("Unconsolidated (solo) figures, as banks and insurers report them.")
                if quarterly and set(kinds) & {"income", "cashflow"}:
                    warnings.append(
                        "Income and cash-flow figures are cumulative from January: Q3 covers nine "
                        "months. Subtract the previous quarter's column for a single quarter."
                    )
            except Exception as e:
                logger.warning(f"İş Yatırım statements failed for {symbol}: {e}")
                warnings.append(f"İş Yatırım statements unavailable ({e}); figures are from Yahoo Finance.")

        if source == "yfinance":
            yahoo_market = "US" if market == MarketType.US else "BIST"
            result = await self._client.yfinance_provider.get_statements(
                symbol, kinds, quarterly, yahoo_market
            )
            loaded, currency = result["statements"], result["currency"]
            if last_n and market == MarketType.US:
                warnings.append("last_n applies to BIST only; Yahoo Finance serves 4-5 periods.")

        statements = [
            {
                "symbol": symbol.upper(), "statement_type": kind,
                "period": "quarterly" if quarterly else "annual", "currency": currency,
                **loaded[kind],
            }
            for kind in kinds if kind in loaded
        ]
        if not statements:
            raise DataNotAvailableError(f"No {' / '.join(kinds)} statement found for {symbol.upper()}")
        missing = [kind for kind in kinds if kind not in loaded]
        if missing:
            warnings.append(f"Not published for {symbol.upper()}: {', '.join(missing)}.")
        return {
            "symbol": symbol.upper(), "source": source,
            "statements": statements, "warnings": warnings,
        }

    async def get_financial_statements(
        self,
        symbols: Union[str, List[str]],
        market: MarketType,
        statement_type: StatementType = StatementType.ALL,
        period: PeriodType = PeriodType.ANNUAL,
        last_n: int = None
    ) -> Dict[str, Any]:
        """Get financial statements (balance sheet, income, cash flow). Returns raw dict."""
        is_multi = isinstance(symbols, list)
        symbol_list = symbols if is_multi else [symbols]
        source = "isyatirim" if market == MarketType.BIST else "yfinance"

        if not is_multi or len(symbol_list) == 1:
            single_result = await self._get_financial_statements_single(
                symbol_list[0], market, statement_type, period, last_n
            )
            return {
                "metadata": self._create_metadata(
                    market, symbol_list, single_result["source"], warnings=single_result["warnings"]
                ),
                "statements": single_result["statements"]
            }

        warnings = []

        async def fetch_one(sym):
            result = await self._get_financial_statements_single(
                sym, market, statement_type, period, last_n
            )
            for w in result.pop("warnings"):
                warnings.append(f"{sym}: {w}")
            return result

        return await self._fan_out_multi(symbol_list, market, source, fetch_one, warnings=warnings)

    # --- Financial Ratios ---

    async def get_financial_ratios(
        self,
        symbol: str,
        market: MarketType,
        ratio_set: RatioSetType = RatioSetType.VALUATION
    ) -> Dict[str, Any]:
        """Get financial ratios and analysis. Returns raw dict."""
        source = "unknown"
        valuation = None
        insights: List[str] = []
        ratio_warnings: List[str] = []
        failures: List[str] = []
        current_price = None

        if market == MarketType.BIST:
            source = "isyatirim"

            if ratio_set in [RatioSetType.VALUATION, RatioSetType.COMPREHENSIVE]:
                try:
                    result = await self._client.get_finansal_oranlar(symbol)
                    if result and not result.get("error"):
                        current_price = result.get("kapanis_fiyati")
                        valuation = {
                            "pe_ratio": result.get("fk_orani"),
                            "pb_ratio": result.get("pd_dd"),
                            "ev_ebitda": result.get("fd_favok"),
                            "ev_sales": result.get("fd_satislar")
                        }

                        # Fallback: borsapy/İş Yatırım frequently omits trailingPE for
                        # BIST names (e.g. ASELS), which then gets null-stripped from the
                        # response and looks like missing data. İş Yatırım's own net
                        # income (netProceeds) is parent-only/solo, so deriving P/E from
                        # it is misleading; yfinance reports a consolidated trailing P/E,
                        # so backfill F/K from there instead of leaving it absent.
                        if valuation.get("pe_ratio") is None:
                            try:
                                yf_result = await self._client.yfinance_provider.get_hizli_bilgi(symbol, market="BIST")
                                bilgi = yf_result.get("bilgiler") if yf_result else None
                                yf_pe = getattr(bilgi, "pe_ratio", None) if bilgi else None
                                if yf_pe:
                                    valuation["pe_ratio"] = round(float(yf_pe), 2)
                                    ratio_warnings.append(
                                        "F/K (P/E) not provided by İş Yatırım; sourced from Yahoo Finance (consolidated trailing P/E)."
                                    )
                                    if current_price is None:
                                        current_price = getattr(bilgi, "last_price", None)
                            except Exception as fallback_err:
                                logger.debug(f"yfinance P/E fallback failed for {symbol}: {fallback_err}")
                    elif result:
                        failures.append(f"Valuation ratios error: {result['error']}")
                except Exception as e:
                    failures.append(f"Valuation ratios error: {e}")

        elif market == MarketType.US:
            source = "yfinance"
            if ratio_set in [RatioSetType.VALUATION, RatioSetType.COMPREHENSIVE]:
                try:
                    figures = await self._client.financial_ratios_provider.get_figures(symbol, "US")
                    info = figures.info
                    current_price = figures.price
                    valuation = {
                        "pe_ratio": info.get("trailingPE"),
                        "forward_pe": info.get("forwardPE"),
                        "pb_ratio": info.get("priceToBook"),
                        "ps_ratio": info.get("priceToSalesTrailing12Months"),
                        "ev_ebitda": info.get("enterpriseToEbitda"),
                        "ev_sales": info.get("enterpriseToRevenue"),
                        "peg_ratio": info.get("trailingPegRatio") or info.get("pegRatio"),
                    }
                except Exception as e:
                    failures.append(f"Valuation ratios error: {e}")
        else:
            raise ValueError(f"get_financial_ratios serves bist and us, not '{market.value}'")

        venue = "US" if market == MarketType.US else "BIST"
        ratios = self._client.financial_ratios_provider
        analyses = {
            "buffett": (RatioSetType.BUFFETT, lambda: self._client.buffett_provider.analyze(symbol, venue)),
            "core_health": (RatioSetType.CORE_HEALTH, lambda: ratios.core_health(symbol, venue)),
            "advanced": (RatioSetType.ADVANCED, lambda: ratios.advanced(symbol, venue)),
        }
        computed: Dict[str, Any] = {}
        for name, (kind, run) in analyses.items():
            if ratio_set not in (kind, RatioSetType.COMPREHENSIVE):
                continue
            try:
                result = await run()
            except Exception as e:
                logger.warning(f"{name} failed for {symbol}: {e}")
                failures.append(f"{name} could not be computed: {e}")
                continue
            source = "yfinance" if ratio_set != RatioSetType.COMPREHENSIVE else source
            computed[name] = result["metrics"]
            insights.extend(i for i in result["insights"] if i not in insights)
            ratio_warnings.extend(w for w in result["warnings"] if w not in ratio_warnings)

        if not computed and not any(v is not None for v in (valuation or {}).values()):
            # An answer with nothing but metadata reads as "this company has no ratios".
            raise DataNotAvailableError(
                f"No {ratio_set.value} ratios for '{symbol}': "
                + ("; ".join(failures) or "the source publishes none for this symbol")
            )

        return {
            "metadata": self._create_metadata(
                market, symbol, source, warnings=failures + ratio_warnings
            ),
            "symbol": symbol.upper(),
            "current_price": current_price,
            "valuation": valuation,
            "buffett": computed.get("buffett"),
            "core_health": computed.get("core_health"),
            "advanced": computed.get("advanced"),
            "insights": insights,
        }

    # --- Corporate Actions ---

    # A blue chip can carry 60 years of quarterly dividends. Keep the recent ones.
    _MAX_DIVIDEND_ROWS = 24

    @staticmethod
    def _unwrap(result: Any) -> Any:
        """A result of gather(return_exceptions=True), raised if it is an exception."""
        if isinstance(result, BaseException):
            raise result
        return result

    async def _get_corporate_actions_single(
        self,
        symbol: str,
        market: MarketType,
        year: Optional[int] = None
    ) -> Dict[str, Any]:
        """Get corporate actions for a single symbol (no metadata)."""
        capital_increases = []
        dividend_history = []
        # An absent section and a failed fetch look identical once rendered; say which.
        fetch_errors: List[str] = []

        payout_task = asyncio.ensure_future(self._get_dividends_single(symbol, market))
        if market == MarketType.BIST:
            increases, rates = await asyncio.gather(
                self._client.get_sermaye_artirimlari(symbol, yil=year or 0),
                self._client.get_isyatirim_temettu(symbol, yil=year or 0),
                return_exceptions=True,
            )
            try:
                result = self._unwrap(increases)
                if result and result.get("sermaye_artirimlari"):
                    for sa in result["sermaye_artirimlari"]:
                        capital_increases.append({
                            "date": sa.get("tarih"),
                            "type_code": sa.get("tip_kodu"),
                            "type_tr": sa.get("tip"),
                            "type_en": sa.get("tip_en"),
                            "rights_issue_rate": sa.get("bedelli_oran"),
                            "rights_issue_amount": sa.get("bedelli_tutar"),
                            "bonus_internal_rate": sa.get("bedelsiz_ic_kaynak_oran"),
                            "bonus_dividend_rate": sa.get("bedelsiz_temettu_oran"),
                            "capital_before": sa.get("onceki_sermaye"),
                            "capital_after": sa.get("sonraki_sermaye")
                        })
            except Exception as e:
                logger.warning(f"Error fetching capital increases: {e}")
                fetch_errors.append(f"Capital increases could not be fetched: {e}")

            try:
                result = self._unwrap(rates)
                if result and result.get("temettuler"):
                    for t in result["temettuler"]:
                        dividend_history.append({
                            "ex_date": t.get("tarih"),
                            "total_amount": t.get("toplam_tutar"),
                            "gross_rate_percent": t.get("brut_oran"),
                            "currency": "TRY",
                        })
            except Exception as e:
                logger.warning(f"Error fetching dividend rates: {e}")
                fetch_errors.append(f"Dividend rates could not be fetched: {e}")

        # get_dividends used to be its own tool. It covered BIST *and* US and carried
        # stock splits, while corporate actions were BIST-only — so absorbing it
        # without merging would have dropped every US dividend and every split.
        #
        # The two dividend sources are genuinely different data and keep different
        # names: `dividends` are per-share cash amounts from yfinance, `dividend_rates`
        # are İş Yatırım's gross percentages of nominal. Collapsing them into one list
        # called `dividend_history` (as both tools did, separately) would have silently
        # mixed lira-per-share with percent-of-nominal.
        payout = await payout_task

        dividends = payout.get("dividend_history") or []
        splits = payout.get("stock_splits") or []
        warnings: List[str] = list(fetch_errors)
        if year:
            # `year` used to reach only the İş Yatırım half, so a 2024 request came back
            # with every dividend since 2004.
            dividends = [d for d in dividends if d["ex_date"].startswith(str(year))]
            splits = [s for s in splits if s["date"].startswith(str(year))]

        # KO has paid a dividend every quarter since 1962 — 258 of them, ~9.7k
        # characters of ancient history nobody asked for. Keep the recent ones and say
        # how many were dropped; a silent truncation reads as "this is all of them".
        if any(c["date"] is None for c in capital_increases):
            warnings.append(
                "A capital increase without a date has no completion date at the source; it is "
                "usually announced but not carried out yet."
            )

        total_dividends = len(dividends)
        if total_dividends > self._MAX_DIVIDEND_ROWS:
            warnings.append(
                f"Showing the {self._MAX_DIVIDEND_ROWS} most recent of "
                f"{total_dividends} dividends. The full history goes back to "
                f"{dividends[0]['ex_date']}; pass `year` to see an earlier one."
            )
            dividends = dividends[-self._MAX_DIVIDEND_ROWS:]

        merged = {
            "symbol": symbol.upper(),
            "annual_dividend": payout.get("annual_dividend"),
            "ex_dividend_date": payout.get("ex_dividend_date"),
            "dividends": dividends,
            "dividends_total_count": total_dividends,
            "stock_splits": splits,
        }
        if market == MarketType.BIST:
            merged["capital_increases"] = capital_increases
            merged["dividend_rates"] = dividend_history
        if not (dividends or splits or capital_increases or dividend_history) and not warnings:
            period = f" in {year}" if year else ""
            warnings.append(
                f"No dividends, splits or capital increases on record for {symbol.upper()}{period}."
            )
        if warnings:
            merged["warnings"] = warnings
        return merged

    async def get_corporate_actions(
        self,
        symbols: Union[str, List[str]],
        market: MarketType = MarketType.BIST,
        year: Optional[int] = None
    ) -> Dict[str, Any]:
        """Get corporate actions (dividends, splits, capital increases). Raw dict."""
        is_multi = isinstance(symbols, list)
        symbol_list = symbols if is_multi else [symbols]
        # BIST capital increases come from İş Yatırım; everything else is yfinance.
        # Reporting "isyatirim" for a US ticker was simply false.
        source = "isyatirim+yfinance" if market == MarketType.BIST else "yfinance"

        if not is_multi or len(symbol_list) == 1:
            single_result = await self._get_corporate_actions_single(symbol_list[0], market, year)
            return {
                "metadata": self._create_metadata(market, symbol_list, source),
                **single_result
            }

        return await self._fan_out_multi(
            symbol_list, market, source,
            lambda s: self._get_corporate_actions_single(s, market, year)
        )

    # --- News ---

    async def get_news(
        self,
        symbol: Optional[str] = None,
        market: MarketType = MarketType.BIST,
        limit: int = 10
    ) -> Dict[str, Any]:
        """Get market news (KAP for BIST). Returns raw dict."""
        source = "unknown"
        news_items = []

        if market == MarketType.BIST and symbol:
            source = "mynet"
            result = await self._client.get_kap_haberleri_mynet(symbol, limit=limit)
            if result and result.get("kap_haberleri"):
                for h in result["kap_haberleri"][:limit]:
                    news_items.append({
                        "id": h.get("haber_id"),
                        "title": h.get("baslik"),
                        "summary": h.get("title_attr"),
                        "source": "KAP",
                        "url": h.get("url"),
                        "published_date": h.get("tarih"),
                        "symbols": [symbol.upper()]
                    })

        return {
            "metadata": self._create_metadata(market, symbol or "market", source),
            "symbol": symbol.upper() if symbol else None,
            "news": news_items
        }

    # --- Screener ---

    async def screen_securities(
        self,
        market: MarketType,
        preset: Optional[str] = None,
        security_type: Optional[str] = None,
        custom_filters: Optional[List[Any]] = None,
        limit: int = 25
    ) -> Dict[str, Any]:
        """Screen securities with presets or custom filters. Returns raw dict."""
        if market == MarketType.BIST:
            if security_type not in (None, "equity"):
                raise ValueError(
                    f"BIST screening covers equities only, not security_type='{security_type}'"
                )
            result = await self._client.bist_screener.screen(preset, custom_filters, limit)
            source, currency = "isyatirim", "TRY"
            description, filters = result["description"], result["filters"]
            total, order, stocks = result["total"], result["sorted_by"], result["stocks"]
        else:
            source, currency = "yfscreen", "USD"
            provider = self._client.yfscreen_provider
            if preset is not None and preset not in provider.PRESET_FILTERS:
                raise ValueError(
                    f"Preset '{preset}' is not available for US securities. "
                    f"Available: {', '.join(provider.PRESET_FILTERS)}"
                )
            result = await provider.screen_securities(
                security_type=security_type or "equity",
                preset=preset,
                custom_filters=custom_filters,
                limit=limit,
            )
            if result.get("error_message"):
                raise ValueError(result["error_message"])
            security_type = result["security_type"]
            description, filters = result["filter_description"], result["filters_applied"]
            total = result["total_results"]
            field, direction = provider._sort_for(preset, security_type)
            order = f"{field} ({'descending' if direction == 'DESC' else 'ascending'})"
            columns = {
                "ticker": "symbol", "name": "name", "price": "price",
                "change_percent": "change_percent", "volume": "volume",
                "market_cap": "market_cap", "net_assets": "net_assets",
                "expense_ratio": "expense_ratio", "ytd_return": "ytd_return",
                "pe_ratio": "pe_ratio", "price_to_book": "pb_ratio",
                "dividend_yield": "dividend_yield", "52w_change": "change_52w_percent",
                "analyst_rating": "analyst_rating",
            }
            stocks = [
                {label: row.get(key) for key, label in columns.items()}
                for row in result["results"]
            ]

        warnings = []
        if not stocks:
            warnings.append(
                "The screen ran and nothing matched. Loosen the filters, or check the units "
                "with help=True."
            )
        elif total > len(stocks):
            warnings.append(f"Showing {len(stocks)} of {total} matches; raise `limit` for more.")
        return {
            "metadata": self._create_metadata(market, "screener", source, warnings=warnings),
            "preset": preset,
            "description": description,
            "security_type": security_type or "equity",
            "filters_applied": json.dumps(filters, ensure_ascii=False) if filters else None,
            "sorted_by": order,
            "currency": currency,
            "total_count": total,
            "stocks": stocks,
        }

    # --- Crypto Market ---

    @staticmethod
    def _exchange_summary(result: Any, quotes: List[Optional[str]]) -> Dict[str, Any]:
        """Counts taken from the lists themselves.

        The models' `total_pairs` / `total_currencies` fields are never filled by either
        provider, so reading them answered an exchange-info request with nothing at all.
        """
        from collections import Counter

        by_quote = Counter(q for q in quotes if q).most_common(8)
        return {
            "pairs_count": len(result.trading_pairs),
            "currencies_count": len(result.currencies) or None,
            "pairs_by_quote_currency": ", ".join(f"{q}: {n}" for q, n in by_quote),
        }

    async def get_crypto_market(
        self,
        symbol: str,
        exchange: ExchangeType,
        data_type: DataType = DataType.TICKER
    ) -> Dict[str, Any]:
        """Get crypto market data. Returns raw dict."""
        market = MarketType.CRYPTO_TR if exchange == ExchangeType.BTCTURK else MarketType.CRYPTO_GLOBAL
        source = exchange.value
        ticker = None
        orderbook = None
        trades = None
        exchange_info = None
        ohlc = None

        # The exchange providers catch their own exceptions and return an empty result
        # carrying `error_message`. Carry it up: a failed fetch and an absent quote are
        # different claims, and the callers were treating them as one.
        upstream_error = None

        if exchange == ExchangeType.BTCTURK:
            if data_type == DataType.TICKER:
                result = await self._client.get_kripto_ticker(pair_symbol=symbol)
                upstream_error = getattr(result, "error_message", None)
                if result and result.ticker_data:
                    t = result.ticker_data[0]
                    ticker = {
                        "symbol": symbol,
                        "pair": t.pair,
                        "exchange": "btcturk",
                        "price": t.last,
                        "bid": t.bid,
                        "ask": t.ask,
                        "volume_24h": t.volume,
                        "change_24h": t.dailyPercent,
                        "high_24h": t.high,
                        "low_24h": t.low,
                        "timestamp": t.timestamp.isoformat() if t.timestamp else None
                    }
            elif data_type == DataType.ORDERBOOK:
                result = await self._client.get_kripto_orderbook(symbol)
                upstream_error = getattr(result, "error_message", None)
                if result and result.orderbook:
                    ob = result.orderbook
                    orderbook = {
                        "symbol": symbol,
                        "pair": symbol,
                        "exchange": "btcturk",
                        "bids": [{"price": b[0], "amount": b[1]} for b in ob.bids[:10]],
                        "asks": [{"price": a[0], "amount": a[1]} for a in ob.asks[:10]],
                        "timestamp": ob.timestamp.isoformat() if ob.timestamp else None
                    }
            elif data_type == DataType.TRADES:
                result = await self._client.get_kripto_trades(symbol)
                upstream_error = getattr(result, "error_message", None)
                if result and result.trades:
                    trades = [
                        {
                            "price": t.price or 0.0,
                            "amount": t.amount or 0.0,
                            "side": t.side,
                            "timestamp": t.date.isoformat() if t.date else ""
                        }
                        for t in result.trades[:20]
                    ]
            elif data_type == DataType.EXCHANGE_INFO:
                result = await self._client.get_kripto_exchange_info()
                upstream_error = getattr(result, "error_message", None)
                if result and result.trading_pairs:
                    exchange_info = self._exchange_summary(
                        result, [p.denominator for p in result.trading_pairs]
                    )
            elif data_type == DataType.OHLC:
                result = await self._client.get_kripto_ohlc(symbol)
                upstream_error = getattr(result, "error_message", None)
                if result and result.ohlc_data:
                    ohlc = [
                        {
                            "date": c.time.isoformat() if c.time else None,
                            "open": c.open,
                            "high": c.high,
                            "low": c.low,
                            "close": c.close,
                            "volume": c.volume,
                        }
                        for c in result.ohlc_data
                    ]

        elif exchange == ExchangeType.COINBASE:
            if data_type == DataType.TICKER:
                result = await self._client.get_coinbase_ticker(product_id=symbol)
                upstream_error = getattr(result, "error_message", None)
                if result and result.ticker_data:
                    t = result.ticker_data[0]
                    ticker = {
                        "symbol": symbol,
                        "pair": t.product_id,
                        "exchange": "coinbase",
                        "price": t.price,
                        "bid": t.bid,
                        "ask": t.ask,
                        "volume_24h": t.volume_24h,
                        "change_24h": t.price_percentage_change_24h,
                        "high_24h": t.high_24h,
                        "low_24h": t.low_24h,
                        "timestamp": None
                    }
            elif data_type == DataType.ORDERBOOK:
                result = await self._client.get_coinbase_orderbook(symbol)
                upstream_error = getattr(result, "error_message", None)
                if result and result.orderbook:
                    ob = result.orderbook
                    orderbook = {
                        "symbol": symbol,
                        "pair": symbol,
                        "exchange": "coinbase",
                        "bids": [{"price": float(b[0]), "amount": float(b[1])} for b in ob.bids[:10]],
                        "asks": [{"price": float(a[0]), "amount": float(a[1])} for a in ob.asks[:10]],
                        "timestamp": None
                    }
            elif data_type == DataType.TRADES:
                result = await self._client.get_coinbase_trades(symbol)
                upstream_error = getattr(result, "error_message", None)
                if result and result.trades:
                    trades = [
                        {
                            "price": t.price or 0.0,
                            "amount": t.size or 0.0,
                            "side": t.side.lower() if t.side else None,
                            "timestamp": t.time.isoformat() if t.time else ""
                        }
                        for t in result.trades[:20]
                    ]
            elif data_type == DataType.EXCHANGE_INFO:
                result = await self._client.get_coinbase_exchange_info()
                upstream_error = getattr(result, "error_message", None)
                if result and result.trading_pairs:
                    exchange_info = self._exchange_summary(
                        result, [p.quote_currency_id for p in result.trading_pairs]
                    )
            elif data_type == DataType.OHLC:
                result = await self._client.get_coinbase_ohlc(symbol, granularity="ONE_DAY")
                upstream_error = getattr(result, "error_message", None)
                if result and result.candles:
                    ohlc = [
                        {
                            "date": c.start.isoformat() if c.start else None,
                            "open": c.open,
                            "high": c.high,
                            "low": c.low,
                            "close": c.close,
                            "volume": c.volume,
                        }
                        for c in result.candles
                    ]

        # BtcTurk returns candles oldest-first, Coinbase newest-first. Normalize to
        # chronological order before capping, so the cap keeps the most recent bars.
        if ohlc:
            ohlc.sort(key=lambda c: c["date"] or "")
            ohlc = ohlc[-100:]

        if not any((ticker, orderbook, trades, exchange_info, ohlc)):
            raise DataNotAvailableError(
                f"No {data_type.value} for '{symbol}' on {source}: "
                f"{upstream_error or 'the exchange returned nothing for this pair'}"
            )
        return {
            "metadata": self._create_metadata(market, symbol, source),
            "data_type": data_type.value if hasattr(data_type, 'value') else str(data_type),
            "ticker": ticker,
            "orderbook": orderbook,
            "trades": trades,
            "exchange_info": exchange_info,
            "ohlc": ohlc,
            "error_message": upstream_error,
        }

    # --- FX Data ---

    async def get_fx_data(
        self,
        symbols: Optional[List[str]] = None,
        category: Optional[str] = None,
        historical: bool = False,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None
    ) -> Dict[str, Any]:
        """Get foreign exchange rates. Returns raw dict.

        The payload is mode-specific: historical mode carries 'historical_data' and
        current mode carries 'rates'. It used to always carry both, so a historical
        request shipped an empty 'rates' list, which the markdown renderer then
        announced as "rates: Sonuç bulunamadı." right next to perfectly good data.
        """
        source = "borsapy"
        rates = []
        historical_data = None

        if historical and symbols and len(symbols) == 1:
            result = await self._client.get_dovizcom_arsiv_veri(
                symbols[0], start_date or "", end_date or ""
            )
            if result and result.ohlc_verileri:
                historical_data = [
                    {
                        "date": v.tarih.isoformat() if v.tarih else "",
                        "open": v.acilis,
                        "high": v.en_yuksek,
                        "low": v.en_dusuk,
                        "close": v.kapanis,
                        "volume": None
                    }
                    for v in result.ohlc_verileri
                ]
            if not historical_data:
                # An empty-but-successful payload reads to an LLM as "this asset
                # exists and has no history", which is a far stronger claim than
                # "the fetch failed". See CLAUDE.md "Common Issues" #7.
                raise DataNotAvailableError(
                    f"No historical FX data for '{symbols[0]}' between "
                    f"{start_date or 'start'} and {end_date or 'now'}"
                )
            return {
                "metadata": self._create_metadata(MarketType.FX, symbols, source),
                "historical_data": historical_data,
            }
        else:
            failed: List[str] = []
            stale: List[str] = []
            if symbols:
                # Fetch all symbols concurrently instead of serially; each
                # get_dovizcom_guncel_kur is an independent network round-trip.
                results = await asyncio.gather(
                    *(self._client.get_dovizcom_guncel_kur(sym) for sym in symbols),
                    return_exceptions=True
                )
                for sym, result in zip(symbols, results):
                    if isinstance(result, Exception):
                        logger.warning(f"FX fetch failed for {sym}: {result}")
                        failed.append(f"{sym}: {result}")
                        continue
                    if result is None or result.guncel_deger is None:
                        # borsapy's get_current asks canlidoviz for a 5-day window;
                        # some items (gram-platin, ons-altin) answer with an empty
                        # body and the provider swallows it into guncel_deger=None.
                        # Dropping the row silently shipped `successful_count: 1`
                        # with no data at all.
                        logger.warning(f"FX quote unavailable for {sym}")
                        reason = getattr(result, "error_message", None)
                        failed.append(f"{sym}: {reason or 'no current quote available'}")
                        continue
                    # `sell` was a double lie. borsapy's get_current does not fetch a
                    # quote at all — it asks canlidoviz for a 5-day history and returns
                    # the last row. So this is a LAST CLOSE, not an ask (the source dict
                    # has no buy/sell keys whatsoever), and it can be two days old.
                    ts = result.son_guncelleme
                    as_of = ts.strftime("%Y-%m-%d") if ts else None
                    if as_of:
                        age = (datetime.now().date() - ts.date()).days
                        if age > 1:
                            stale.append(f"{sym} ({as_of}, {age} days old)")

                    rates.append({
                        "symbol": sym,
                        "name": " / ".join(FX_ASSET_NAMES.get(sym, (result.varlik_adi or sym,))[:2]),
                        "last": result.guncel_deger,
                        "currency": result.birim,
                        "as_of": as_of,
                        "change": result.degisim,
                        "change_percent": result.degisim_yuzde,
                    })

            if not rates:
                raise DataNotAvailableError(
                    "No current FX quotes for "
                    f"{', '.join(symbols or ['all'])}. " + "; ".join(failed)
                )

        payload = {
            "metadata": self._create_metadata(MarketType.FX, symbols or ["all"], source),
            "rates": rates,
        }
        if stale:
            payload.setdefault("warnings", []).append(
                "These are the last published closes, not live quotes, and they are "
                f"stale: {', '.join(stale)}. Do not treat them as the price right now."
            )
        # A partial batch keeps its good rows, but never silently: one dead symbol
        # among five must not read as five healthy quotes.
        if failed:
            payload.setdefault("warnings", []).extend(
                f"No current quote for {f}" for f in failed
            )
        return payload

    # --- Fund Data ---

    # A window this wide around each endpoint stays under TokenOptimizer's 30-day
    # daily/weekly threshold, so the bars we price from are real daily closes.
    #
    # Fetching the WHOLE comparison window instead would be the obvious thing and the
    # wrong one: a 6-month span comes back resampled to weekly bars, and
    # first_on_or_after(start) would then land on some Monday's bucket rather than the
    # close on the day actually requested.
    _ENDPOINT_PAD_DAYS = 12

    async def _canonical_window(self, ref, start_date: str, end_date: str):
        """Fetch just enough of an asset's history to price both endpoints."""
        from providers.canonical_series import to_canonical

        pad = timedelta(days=self._ENDPOINT_PAD_DAYS)
        s = datetime.fromisoformat(start_date)
        e = datetime.fromisoformat(end_date)

        # One fetch if the padded endpoint windows would meet anyway; two if not.
        if (e - s).days <= 2 * self._ENDPOINT_PAD_DAYS:
            windows = [((s - pad).strftime("%Y-%m-%d"), e.strftime("%Y-%m-%d"))]
        else:
            windows = [
                ((s - pad).strftime("%Y-%m-%d"), (s + pad).strftime("%Y-%m-%d")),
                ((e - pad).strftime("%Y-%m-%d"), e.strftime("%Y-%m-%d")),
            ]

        merged = []
        for w_start, w_end in windows:
            if ref.market == "fund":
                raw = await self.get_fund_price_series(ref.symbol, w_start, w_end)
            else:
                raw = await self.get_historical_data(
                    ref.symbol, MarketType(ref.market),
                    start_date=w_start, end_date=w_end,
                )
            merged.append(to_canonical(raw, market=ref.market))

        if len(merged) == 1:
            return merged[0]

        # Same asset, two windows: one series, deduplicated by date.
        seen = {}
        for series in merged:
            for bar in series.bars:
                seen[bar.date] = bar
        from providers.canonical_series import CanonicalSeries
        return CanonicalSeries(meta=merged[0].meta, bars=list(seen.values()))

    async def get_technical_analysis_multi(
        self,
        symbols: List[str],
        market: MarketType,
        timeframe: str = "1d",
        include_pivots: bool = False,
    ) -> Dict[str, Any]:
        """Several symbols' indicators in parallel."""
        async def one(s):
            raw = await self.get_technical_analysis(
                s, resolve_market(market, s), timeframe, include_pivots=include_pivots
            )
            raw.pop("metadata", None)
            return raw

        return await self._fan_out_multi(symbols, market, "mixed", one)

    async def get_financial_ratios_multi(
        self,
        symbols: List[str],
        market: MarketType,
        ratio_set: "RatioSetType",
    ) -> Dict[str, Any]:
        """Several symbols' ratios in parallel."""
        async def one(s):
            raw = await self.get_financial_ratios(s, market, ratio_set)
            raw.pop("metadata", None)
            return raw

        return await self._fan_out_multi(symbols, market, "mixed", one)

    async def get_sector_comparison_multi(
        self,
        symbols: List[str],
        market: MarketType,
    ) -> Dict[str, Any]:
        """Several symbols' sector positioning in parallel."""
        async def one(s):
            raw = await self.get_sector_comparison(s, market)
            raw.pop("metadata", None)
            return raw

        return await self._fan_out_multi(symbols, market, "mixed", one)

    async def get_historical_data_multi(
        self,
        symbols: List[str],
        market: MarketType,
        period: Optional[str] = None,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        adjust: bool = True,
    ) -> Dict[str, Any]:
        """Several symbols' history in parallel, under the standard multi envelope."""
        return await self._fan_out_multi(
            symbols, market, "mixed",
            lambda s: self._historical_single_body(
                s, market, period, start_date, end_date, adjust
            ),
        )

    async def _historical_single_body(
        self, symbol, market, period, start_date, end_date, adjust
    ) -> Dict[str, Any]:
        raw = await self.get_historical_data(
            symbol, resolve_market(market, symbol), period, start_date, end_date, adjust=adjust
        )
        raw.pop("metadata", None)
        return raw

    async def get_quote(
        self,
        symbol: Union[str, List[str]],
        market: MarketType,
    ) -> Dict[str, Any]:
        """"What is it worth right now" — for a stock, a currency, a metal or a coin.

        Absorbs get_quick_info (equity metrics), get_fx_data's current mode, and
        get_crypto_market's ticker mode. They asked one question through three shapes.

        Each market answers with what it actually has: equities carry P/E, P/B and the
        52-week range; FX carries a dealer quote; crypto carries bid/ask and 24h volume.
        The skeleton is shared, the payload is not padded with nulls to pretend
        otherwise.
        """
        if market in (MarketType.BIST, MarketType.US):
            return await self.get_quick_info(symbol, market)

        symbols = symbol if isinstance(symbol, list) else [symbol]

        if market == MarketType.FX:
            return await self.get_fx_data(symbols=symbols, historical=False)

        if market in (MarketType.CRYPTO, MarketType.CRYPTO_TR, MarketType.CRYPTO_GLOBAL):
            async def one(sym):
                on_btcturk = resolve_market(market, sym) == MarketType.CRYPTO_TR
                exchange = ExchangeType.BTCTURK if on_btcturk else ExchangeType.COINBASE
                raw = await self.get_crypto_market(sym, exchange, DataType.TICKER)
                return {"symbol": sym, **raw["ticker"]}

            results = await asyncio.gather(*(one(s) for s in symbols), return_exceptions=True)
            quotes = [r for r in results if not isinstance(r, Exception)]
            failures = [f"{s}: {r}" for s, r in zip(symbols, results) if isinstance(r, Exception)]
            if not quotes:
                raise DataNotAvailableError("; ".join(failures))
            return {
                "metadata": self._create_metadata(
                    market, symbols, "exchange", successful=len(quotes), failed=len(failures),
                    warnings=failures,
                ),
                "quotes": quotes,
            }

        raise ValueError(
            f"get_quote does not serve market '{market.value}'. "
            "Supported: bist, us, fx, crypto."
        )

    async def compare_assets(
        self,
        assets: List[Any],
        start_date: str,
        end_date: Optional[str] = None,
        base_currency: str = "TRY",
        initial_amount: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Compare period returns across markets, in TRY and USD.

        The whole reason this exists: answering "ASELS mi altın mı?" took six tool
        calls and left the currency conversion and the window alignment to the model.
        """
        from providers.asset_resolver import AssetResolver
        from providers.compare import AssetWindow, compute_comparison

        end_date = end_date or datetime.now().strftime("%Y-%m-%d")
        if start_date >= end_date:
            raise ValueError(
                f"start_date ({start_date}) must be before end_date ({end_date})"
            )

        if not hasattr(self, "_asset_resolver"):
            self._asset_resolver = AssetResolver(self._client)

        refs = [await self._asset_resolver.resolve(a) for a in assets]

        # USDTRY is fetched over the same padded windows and read at each asset's own
        # endpoint dates, so a fund converting a day earlier than a stock uses the rate
        # that applied on the day it actually traded.
        from providers.asset_resolver import AssetRef
        usdtry = await self._canonical_window(
            AssetRef("USD", "fx"), start_date, end_date
        )

        series = await asyncio.gather(
            *(self._canonical_window(r, start_date, end_date) for r in refs)
        )

        rows = compute_comparison(
            [AssetWindow(s) for s in series],
            usdtry,
            start_date=start_date,
            end_date=end_date,
            initial_amount=initial_amount,
            base_currency=base_currency,
        )

        warnings = [
            "Returns are PRICE returns and exclude dividends. Splits are adjusted.",
        ]
        for row in rows:
            for w in row.pop("warnings", []):
                if w not in warnings:
                    warnings.append(f"{row['asset']}: {w}")

        return {
            "metadata": {
                "window": f"{start_date} .. {end_date}",
                "base_currency": base_currency,
                "fx_series": "USD (borsapy/canlidoviz)",
                "initial_amount": initial_amount,
                "resolved": [f"{r.symbol}={r.market}" for r in refs],
            },
            "comparison": rows,
            "warnings": warnings,
        }

    async def get_fund_price_series(
        self,
        symbol: str,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
    ) -> Dict[str, Any]:
        """A fund's full NAV series, for the canonical layer.

        `get_fund_data` calls fund.history() but only ever emits 7 rows of
        `recent_prices`, so there was no path to a fund's price history at all.

        TEFAS is close-only: no OHLC, no volume. The v2 API accepts only fixed period
        buckets (5 years is the maximum); borsapy serves an arbitrary window by
        fetching the smallest covering bucket and filtering client-side.

        The `published_date` here is TEFAS's `tarih`. It is NOT the date the NAV is
        marked to — see canonical_series.fund_valuation_date, which shifts it back a
        trading day. Callers must go through to_canonical() rather than reading these
        dates as session dates.
        """
        import borsapy as bp

        fund = bp.Fund(symbol.upper())
        hist = await asyncio.get_running_loop().run_in_executor(
            None, lambda: fund.history(start=start_date, end=end_date)
        )
        if hist is None or len(hist) == 0:
            raise DataNotAvailableError(
                f"No NAV history for fund '{symbol}' between "
                f"{start_date or 'start'} and {end_date or 'now'}"
            )

        rows = [
            {"published_date": idx.strftime("%Y-%m-%d"), "close": float(row["Price"])}
            for idx, row in hist.iterrows()
        ]
        return {
            "symbol": symbol.upper(),
            "currency": "TRY",
            "source": "tefas",
            "data": rows,
        }

    async def get_fund_data(
        self,
        symbol: str,
        include_portfolio: bool = False,
        include_performance: bool = False,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None
    ) -> Dict[str, Any]:
        """Get mutual fund data using borsapy. Returns raw dict.

        Args:
            symbol: Fund code (e.g., TPC, IPB)
            include_portfolio: Include portfolio allocation
            include_performance: Include performance history
            start_date: Custom range start (YYYY-MM-DD) for calculating custom_return
            end_date: Custom range end (YYYY-MM-DD) for calculating custom_return
        """
        import borsapy as bp
        from datetime import datetime, timedelta

        from providers.tefas_allocation import (
            rows_from_frame,
            to_matrix,
            unlabeled_codes,
        )

        source = "borsapy"
        fund_info = None
        portfolio = None
        portfolio_history = None
        performance = None
        custom_return = None
        recent_prices = None
        warnings = []

        loop = asyncio.get_event_loop()
        try:
            fund = await loop.run_in_executor(None, bp.Fund, symbol.upper())
            info = await loop.run_in_executor(None, lambda: fund.info)

            if not info:
                raise ValueError(
                    f"No data for fund: {symbol.upper()}. The code may be delisted or "
                    f"misspelled - use search_symbol(market='fund') to find valid codes."
                )

            if info:
                # Calculate weekly return from history if not provided
                weekly_return = info.get("weekly_return")
                if weekly_return is None:
                    try:
                        week_start = (datetime.now() - timedelta(days=7)).strftime('%Y-%m-%d')
                        hist = await loop.run_in_executor(None, lambda: fund.history(start=week_start))
                        if hist is not None and len(hist) >= 2:
                            first_price = hist['Price'].iloc[0]
                            last_price = hist['Price'].iloc[-1]
                            weekly_return = round(((last_price / first_price) - 1) * 100, 2)
                    except Exception as e:
                        logger.debug(f"Could not calculate weekly return for {symbol}: {e}")

                # Calculate custom range return if dates provided.
                # TEFAS publishes prices at 6-decimal precision; keep that here so
                # callers can read the actual announced price instead of deriving it
                # from a rounded percentage.
                if start_date:
                    try:
                        hist = await loop.run_in_executor(None, lambda: fund.history(start=start_date, end=end_date))
                        if hist is not None and len(hist) >= 1:
                            first_price = float(hist['Price'].iloc[0])
                            last_price = float(hist['Price'].iloc[-1])
                            actual_start = str(hist.index[0])[:10]
                            actual_end = str(hist.index[-1])[:10]
                            custom_return = {
                                "start_date": actual_start,
                                "end_date": actual_end,
                                "start_price": round(first_price, 6),
                                "end_price": round(last_price, 6),
                                "return_percent": (
                                    round(((last_price / first_price) - 1) * 100, 4)
                                    if len(hist) >= 2 and first_price and last_price else None
                                ),
                                "days": len(hist),
                                "requested_start": start_date,
                                "requested_end": end_date or datetime.now().strftime('%Y-%m-%d'),
                            }
                    except Exception as e:
                        warnings.append(f"custom_return unavailable: {e}")

                # Recent trading-day prices (actual announced prices, 6-decimal).
                # Lets callers read "yesterday"/last announced price directly from
                # the list instead of back-calculating from a rounded daily_return.
                # history() already returns trading days only, so holidays/weekends
                # are skipped automatically: recent_prices[0] is the last announced
                # price, recent_prices[1] the prior trading day, and so on.
                try:
                    rp_start = (datetime.now() - timedelta(days=16)).strftime('%Y-%m-%d')
                    rp_hist = await loop.run_in_executor(None, lambda: fund.history(start=rp_start))
                    if rp_hist is not None and len(rp_hist) >= 1:
                        recent_rows = []
                        for date_idx, price in rp_hist['Price'].items():
                            if not price > 0:
                                continue  # a closed fund's last rows
                            recent_rows.append({
                                "date": str(date_idx)[:10],
                                "price": round(float(price), 6),
                            })
                        # Newest first, keep last ~7 trading days
                        recent_rows.sort(key=lambda r: r["date"], reverse=True)
                        recent_prices = recent_rows[:7]
                except Exception as e:
                    logger.debug(f"Could not build recent_prices for {symbol}: {e}")

                info, not_traded = self._fund_figures(info)
                if not_traded:
                    weekly_return = None
                    warnings.append(not_traded)

                fund_info = {
                    "code": info.get("fund_code"),
                    "name": info.get("name"),
                    "category": info.get("category"),
                    "company": info.get("founder") or None,
                    "price": info.get("price"),
                    "total_assets": info.get("fund_size"),
                    "investor_count": info.get("investor_count"),
                    "daily_return": info.get("daily_return"),
                    "weekly_return": weekly_return,
                    "return_1m": info.get("return_1m"),
                    "return_3m": info.get("return_3m"),
                    "return_6m": info.get("return_6m"),
                    "return_ytd": info.get("return_ytd"),
                    "return_1y": info.get("return_1y"),
                    "return_3y": info.get("return_3y"),
                    "return_5y": info.get("return_5y"),
                    "category_rank": info.get("category_rank"),
                    "category_fund_count": info.get("category_fund_count"),
                    "market_share": info.get("market_share"),
                    "isin": info.get("isin"),
                    "kap_link": info.get("kap_link"),

                    # When you can actually trade this, and when the money moves.
                    # TEFAS hands these over and the tool used to throw them away —
                    # which matters precisely because a fund's NAV is already a trading
                    # day behind (see canonical_series.fund_valuation_date). Without
                    # them, the price you are shown is not an executable price.
                    "order_cutoff_time": info.get("last_trading_time"),
                    "order_open_time": info.get("first_trading_time"),
                    "buy_valor_days": info.get("buy_valor"),
                    "sell_valor_days": info.get("sell_valor"),
                }

                if include_performance:
                    try:
                        window = (
                            {"start": start_date, "end": end_date} if start_date
                            else {"period": "1y"}
                        )
                        prices = (await run_blocking(fund.history, **window))["Price"]
                        prices = prices[prices > 0]
                        if len(prices) > 100:
                            # The last price of each week, under its own date.
                            weeks = prices.groupby(prices.index.to_period("W"))
                            prices = prices.loc[[week.index[-1] for _, week in weeks]]
                            warnings.append("performance_history shows the last price of each week.")
                        performance = [
                            {"date": str(day)[:10], "price": round(float(price), 6)}
                            for day, price in prices.items()
                        ]
                        if not performance:
                            warnings.append("TEFAS has no prices in the requested window.")
                    except Exception as e:
                        warnings.append(f"Price history unavailable: {e}")

                # Portfolio allocation, via borsapy >=0.11.0.
                # Not info["allocation"] — that stays None; it belongs to the
                # pre-0.11 code path. Fund.allocation hits TEFAS's renamed JSON
                # endpoint and owns the window cap, rate limiting and universe
                # probing, so nothing upstream-specific lives here.
                if include_portfolio:
                    # start_date/end_date already scope this call's window, so
                    # they scope the allocation too rather than introducing a
                    # second time contract (CLAUDE.md: period XOR start/end).
                    try:
                        if start_date:
                            alloc_df = await loop.run_in_executor(
                                None,
                                lambda: fund.allocation_history(
                                    start=start_date, end=end_date
                                ),
                            )
                        else:
                            alloc_df = await loop.run_in_executor(
                                None, lambda: fund.allocation
                            )
                        rows = rows_from_frame(alloc_df)
                    except Exception as exc:
                        # The fund data itself is fine; only the optional
                        # breakdown is missing. Say why instead of returning a
                        # silent null that reads as "holds nothing".
                        logger.warning(f"allocation failed for {symbol}: {exc}")
                        warnings.append(f"Portfolio allocation unavailable: {exc}")
                    else:
                        portfolio = rows[-1] if rows else None
                        if start_date:
                            # date x asset matrix, not a list of nested lists:
                            # the latter renders as raw JSON inside a TSV cell.
                            portfolio_history = to_matrix(rows)

                        unlabeled = unlabeled_codes(rows)
                        if unlabeled:
                            warnings.append(
                                "TEFAS asset codes without a verified Turkish label "
                                "are returned with label=null rather than a guessed "
                                "name: " + ", ".join(unlabeled)
                            )

        except Exception as e:
            # Do not swallow: an unknown/delisted fund code makes borsapy raise
            # DataNotAvailableError, and returning an empty-but-successful payload
            # here reads to a caller as "fund exists, has no data".
            logger.warning(f"borsapy fund error for {symbol}: {e}")
            raise

        result = {
            "metadata": self._create_metadata(MarketType.FUND, symbol, source),
            "fund": fund_info,
            "portfolio": portfolio,
            "portfolio_history": portfolio_history,
            "performance_history": performance,
            "custom_return": custom_return,
            "recent_prices": recent_prices
        }
        if warnings:
            result["warnings"] = warnings
        return result

    # --- Index Data ---

    async def get_index_data(
        self,
        code: str,
        market: MarketType = MarketType.BIST,
        include_components: bool = False
    ) -> Dict[str, Any]:
        """Get stock market index data. Returns raw dict."""
        source = "unknown"
        index_info = None
        components = []
        warnings: List[str] = []

        if market == MarketType.BIST:
            # borsapy is the only source here that carries the index *level*. KAP's
            # index search returns the code/name only, which is why this tool used
            # to answer without a price at all.
            source = "borsapy"
            import borsapy as bp
            loop = asyncio.get_event_loop()
            idx_code = code.upper().strip()

            index_obj = await loop.run_in_executor(None, bp.Index, idx_code)
            info = await loop.run_in_executor(None, lambda: index_obj.info)

            if not info:
                raise ValueError(
                    f"No data for index: {idx_code}. Use a BIST index code such as "
                    f"XU100, XU030, or XBANK."
                )

            index_info = {
                "code": info.get("symbol") or idx_code,
                "name": info.get("name") or info.get("description"),
                "market": "bist",
                "value": info.get("last"),
                "change": info.get("change"),
                "change_percent": info.get("change_percent"),
                "open": info.get("open"),
                "high": info.get("high"),
                "low": info.get("low"),
                "previous_close": info.get("prev_close"),
                # A NaN or a "no data" marker is absence, not a volume.
                "volume": sanitize_volume(info.get("volume")),
            }
            if index_info["volume"] is None:
                warnings.append(NO_VOLUME_WARNING)

            if include_components:
                symbols = await loop.run_in_executor(None, lambda: index_obj.component_symbols)

                # Enrich with company names from KAP's cached list (borsapy returns
                # bare tickers). Names are a nicety; a KAP miss must not drop the row.
                names = await self._kap_names()

                for s in (symbols or []):
                    components.append({
                        "symbol": s,
                        "name": names.get(s),
                        "weight": None,
                        "sector": None
                    })
                index_info["components_count"] = len(components)

        elif market == MarketType.US:
            source = "yfinance"
            idx = await self._client.get_us_index_info(code.strip().upper()) or {}
            value, previous = idx.get("current_price"), idx.get("previous_close")
            if value is None:
                raise DataNotAvailableError(
                    f"No data for index '{code}'"
                    + (f": {idx['error']}" if idx.get("error") else "")
                    + ". Use a Yahoo index code such as ^GSPC, ^NDX, ^DJI, or an ETF "
                    "such as SPY or QQQ."
                )
            index_info = {
                "code": idx.get("ticker"),
                "name": idx.get("name"),
                "description": idx.get("description") or None,
                "market": "us",
                "value": value,
                "change": round(value - previous, 4) if previous else None,
                "change_percent": idx.get("change_percent"),
                "previous_close": previous,
                "high": idx.get("day_high"),
                "low": idx.get("day_low"),
                "week_52_high": idx.get("fifty_two_week_high"),
                "week_52_low": idx.get("fifty_two_week_low"),
                "ytd_return": idx.get("ytd_return"),
                "return_1y": idx.get("yearly_return"),
                "components_count": idx.get("approx_companies") or None,
            }
            if include_components:
                warnings.append(
                    "Constituents are published for BIST indices only; the count above is "
                    "approximate."
                )

        result = {
            "metadata": self._create_metadata(market, code, source),
            "index": index_info,
            "components": components
        }
        if warnings:
            result["warnings"] = warnings
        return result

    # --- Sector Comparison ---

    # BIST sector indices, narrowest first so a bank resolves to XBANK (12 members)
    # rather than the broad XUMAL (150). XILTM is tiny but still the right bucket.
    _SECTOR_INDICES = [
        "XILTM", "XBANK", "XELKT", "XUTEK", "XGIDA",
        "XHOLD", "XUHIZ", "XUMAL", "XUSIN",
    ]
    _MAX_PEERS = 24

    async def _bist_sector_peers(self, target: str) -> tuple:
        """Resolve a BIST ticker to its sector index and that index's other members."""
        import borsapy as bp
        loop = asyncio.get_event_loop()

        if not getattr(self, "_sector_membership", None):
            def load(ix):
                try:
                    return ix, list(bp.Index(ix).component_symbols or [])
                except Exception as e:
                    logger.warning(f"Could not load components for {ix}: {e}")
                    return ix, []

            pairs = await asyncio.gather(
                *(loop.run_in_executor(None, load, ix) for ix in self._SECTOR_INDICES)
            )
            self._sector_membership = dict(pairs)

        membership = self._sector_membership
        sector_index = next(
            (ix for ix in self._SECTOR_INDICES if target in membership.get(ix, [])),
            None
        )
        if not sector_index:
            return [], None

        peers = [s for s in membership[sector_index] if s != target]

        # Broad indices (XUSIN has 246 members) would be neither useful nor cheap to
        # price, so narrow them to the liquid BIST-100 names before capping.
        if len(peers) > self._MAX_PEERS:
            try:
                xu100 = set(
                    await loop.run_in_executor(
                        None, lambda: bp.Index("XU100").component_symbols or []
                    )
                )
                liquid = [s for s in peers if s in xu100]
                if liquid:
                    peers = liquid
            except Exception as e:
                logger.warning(f"Could not narrow peers by XU100: {e}")

        return peers[: self._MAX_PEERS], sector_index

    async def _fetch_bist_metrics(self, symbols: List[str]) -> Dict[str, Dict[str, Any]]:
        """Valuation of several BIST tickers from the screener's market-wide table.

        Loss-makers are included: asking the screener for P/E >= 0 used to drop them from
        their own sector.
        """
        rows = await self._client.bist_screener.metrics(symbols, ["market_cap", "pe", "pb"])
        return {
            symbol: {
                "name": row.get("name"),
                "market_cap": row.get("market_cap"),
                "pe_ratio": row.get("pe"),
                "pb_ratio": row.get("pb"),
            }
            for symbol, row in rows.items()
        }

    # Yahoo lists the same company again under its over-the-counter lines.
    _MIN_PEER_CAP = 300_000_000   # USD; below it the medians describe shells, not peers
    _US_EXCHANGES = {"NMS", "NYQ", "NGM", "NCM", "ASE", "BTS", "PCX"}

    async def _us_sector_peers(self, target: str) -> tuple:
        """(sector, industry, peers) from Yahoo's screener, largest first."""
        ticker = self._client.yfinance_provider._get_ticker(target, market="US")
        info = await run_blocking(lambda: dict(ticker.info or {}))
        sector, industry = info.get("sector"), info.get("industry")
        if not sector:
            raise DataNotAvailableError(
                f"No sector is published for '{target}'; it may be an ETF, an index or an "
                "unknown symbol"
            )
        rows: Dict[str, Dict[str, Any]] = {}
        for field, value in (("industry", industry), ("sector", sector)):
            # Fewer than five listed peers is not a comparison; widen to the sector.
            if not value or len(rows) >= 5:
                continue
            found = await self._client.yfscreen_provider.screen_securities(
                custom_filters=[
                    ["eq", [field, value]], ["gt", ["intradaymarketcap", self._MIN_PEER_CAP]]
                ],
                limit=100,
            )
            if found.get("error_message"):
                raise RuntimeError(f"Peer lookup failed: {found['error_message']}")
            for row in found["results"]:
                # Preferred shares, warrants and units come without a market cap.
                if (row["market_cap"] and row["exchange"] in self._US_EXCHANGES
                        and len(rows) < self._MAX_PEERS):
                    rows.setdefault(row["ticker"], row)
        peers = [
            {
                "symbol": symbol,
                "name": row["name"],
                "market_cap": row["market_cap"],
                "pe_ratio": row["pe_ratio"],
                "pb_ratio": row["price_to_book"],
                "dividend_yield": row["dividend_yield"],
                "change_percent": row["change_percent"],
                "is_target": symbol == target,
            }
            for symbol, row in rows.items()
        ]
        if not any(p["is_target"] for p in peers):
            same_currency = info.get("financialCurrency") == info.get("currency")
            peers.append({
                "symbol": target,
                "name": info.get("shortName") or info.get("longName"),
                "market_cap": info.get("marketCap"),
                "pe_ratio": info.get("trailingPE"),
                "pb_ratio": info.get("priceToBook") if same_currency else None,
                "dividend_yield": info.get("dividendYield"),
                "change_percent": info.get("regularMarketChangePercent"),
                "is_target": True,
            })
        return sector, industry, peers

    async def get_sector_comparison(
        self,
        symbol: str,
        market: MarketType
    ) -> Dict[str, Any]:
        """Get sector comparison for a stock. Returns raw dict."""
        source = "yfinance"
        sector = None
        industry = None
        peers = []

        if market == MarketType.BIST:
            source = "isyatirim"
            target = symbol.upper().strip()

            # Peers come from the BIST sector index the stock actually belongs to.
            # This used to pass [symbol] into a multi-stock comparison helper, so the
            # "sector average" was just the stock's own P/E and it had no peers.
            peer_symbols, sector_index = await self._bist_sector_peers(target)
            sector = sector_index

            metrics = await self._fetch_bist_metrics([target] + peer_symbols)

            for sym, m in metrics.items():
                peers.append({
                    "symbol": sym,
                    "name": m.get("name") or sym,
                    "market_cap": m.get("market_cap"),
                    "pe_ratio": m.get("pe_ratio"),
                    "pb_ratio": m.get("pb_ratio"),
                    "is_target": sym == target,
                })

        elif market == MarketType.US:
            sector, industry, peers = await self._us_sector_peers(symbol.upper().strip())

        if not peers:
            raise DataNotAvailableError(
                f"No sector peers for '{symbol}': it belongs to none of the BIST sector "
                f"indices ({', '.join(self._SECTOR_INDICES)}), or the symbol is unknown"
            )
        peers.sort(key=lambda p: p.get("market_cap") or 0, reverse=True)

        # Median, not mean. A sector index routinely contains one peer trading at a P/E in
        # the thousands (post-loss recovery), and a mean over that is not a number anyone
        # should compare against. Losses are left out of it: a negative P/E is not cheap.
        import statistics

        def median(key: str) -> Optional[float]:
            values = [p[key] for p in peers if p.get(key) and p[key] > 0]
            return round(statistics.median(values), 2) if values else None

        return {
            "metadata": self._create_metadata(market, symbol, source),
            "symbol": symbol.upper(),
            "sector": sector,
            "industry": industry,
            "sector_median_pe": median("pe_ratio"),
            "sector_median_pb": median("pb_ratio"),
            "peers": peers
        }

    # --- News Detail (Phase 2) ---

    async def get_news_detail(
        self,
        news_id: str,
        page: int = 1
    ) -> Dict[str, Any]:
        """Get detailed news content by news ID/URL. Returns raw dict."""
        source = "mynet"

        if news_id.startswith("http"):
            news_url = await validate_news_url(news_id)
        else:
            news_url = f"https://finans.mynet.com/borsa/haberdetay/{news_id}/"

        result = await self._client.get_kap_haber_detayi_mynet(news_url, page)

        title = ""
        content = None
        summary = None
        url = None
        published_date = None
        symbols = []
        total_pages = None

        if result:
            title = result.get("baslik", "")
            content = result.get("markdown_icerik", "")
            summary = result.get("belge_turu", "")
            url = result.get("haber_url", news_id)
            published_date = result.get("tarih", "")
            symbols = result.get("semboller", [])
            total_pages = result.get("toplam_sayfa", 1)

        return {
            "metadata": self._create_metadata(MarketType.BIST, news_id, source),
            "news_id": news_id,
            "title": title,
            "content": content,
            "summary": summary,
            "source": "KAP",
            "url": url,
            "published_date": published_date,
            "symbols": symbols,
            "page": page,
            "total_pages": total_pages
        }

    # --- Islamic Finance Compliance (Phase 4) ---

    async def get_islamic_compliance(
        self,
        symbol: str
    ) -> Dict[str, Any]:
        """Get Islamic finance (katilim finans) compliance status for a BIST stock. Returns raw dict."""
        result = await self._client.get_katilim_finans_uygunluk(symbol)

        is_compliant = False
        compliance_status = "Bilinmiyor"
        compliance_details = None
        last_updated = None

        if result:
            # Handle both Pydantic model and dict responses
            if hasattr(result, 'katilim_endeksi_dahil'):
                # Pydantic model (KatilimFinansUygunlukSonucu)
                is_compliant = result.katilim_endeksi_dahil if result.katilim_endeksi_dahil else False
                compliance_status = "Uygun" if is_compliant else ("Veri bulunamadı" if not result.veri_bulundu else "Uygun Değil")
                compliance_details = ", ".join(result.katilim_endeksleri) if result.katilim_endeksleri else None
                last_updated = None
            elif hasattr(result, 'get'):
                # Dict response
                is_compliant = result.get("katilim_endeksi_dahil", result.get("uygun", False))
                compliance_status = result.get("durum", "Bilinmiyor")
                compliance_details = result.get("detay", "")
                last_updated = result.get("guncelleme_tarihi", "")

        return {
            "is_compliant": is_compliant,
            "compliance_status": compliance_status,
            "compliance_details": compliance_details,
            "source": "kap",
            "last_updated": last_updated
        }

    # --- Fund Comparison (Phase 5) ---

    async def screen_funds(self, **query) -> Dict[str, Any]:
        result = await self._client.fund_screener.screen(**query)
        return {
            "metadata": {
                "source": "tefas", "timestamp": datetime.now().isoformat(),
                "fund_type": query.get("fund_type"), "category_filter": query.get("category"),
                "sort_by": query.get("sort_by"),
            },
            **result,
        }

    @staticmethod
    def _fund_figures(info: Dict[str, Any]) -> Tuple[Dict[str, Any], Optional[str]]:
        """A closed fund's figures come back as zeros; a zero price reads as -100% overnight."""
        if info.get("price"):
            return info, None
        figures = {
            key: None if isinstance(value, (int, float)) else value for key, value in info.items()
        }
        status = info.get("tefas_status")
        return figures, (
            "TEFAS publishes no current price for this fund"
            + (f" (status: {status})" if status else "")
            + "; it has probably been closed or merged, so its returns are left out."
        )

    async def compare_funds(
        self,
        fund_codes: List[str],
        fund_type: str = "EMK",
        start_date: Optional[str] = None,
        end_date: Optional[str] = None
    ) -> Dict[str, Any]:
        """Compare multiple funds side by side using borsapy. Returns raw dict."""
        import borsapy as bp
        from datetime import datetime, timedelta

        source = "borsapy"
        funds = []
        comparison_date = datetime.now().strftime('%Y-%m-%d')
        warnings = []

        for fund_code in fund_codes[:10]:  # Max 10 funds
            try:
                fund = bp.Fund(fund_code.upper())
                info = await run_blocking(lambda: fund.info)

                if info:
                    # Calculate weekly return from history if not provided
                    weekly_return = info.get("weekly_return")
                    if weekly_return is None:
                        try:
                            week_start = (datetime.now() - timedelta(days=7)).strftime('%Y-%m-%d')
                            hist = await run_blocking(fund.history, start=week_start)
                            if hist is not None and len(hist) >= 2:
                                first_price = hist['Price'].iloc[0]
                                last_price = hist['Price'].iloc[-1]
                                weekly_return = round(((last_price / first_price) - 1) * 100, 2)
                        except Exception:
                            pass

                    # Calculate custom range return if dates provided
                    custom_return = None
                    info, not_traded = self._fund_figures(info)
                    if not_traded:
                        weekly_return = None
                        warnings.append(f"{fund_code.upper()}: {not_traded}")

                    if start_date:
                        try:
                            hist = await run_blocking(
                                fund.history, start=start_date, end=end_date
                            )
                            if hist is not None and len(hist) >= 2 and hist['Price'].iloc[-1] > 0:
                                first_price = hist['Price'].iloc[0]
                                last_price = hist['Price'].iloc[-1]
                                custom_return = round(((last_price / first_price) - 1) * 100, 2)
                        except Exception as e:
                            warnings.append(f"{fund_code}: custom_return unavailable: {e}")

                    funds.append({
                        "code": info.get("fund_code"),
                        "name": info.get("name"),
                        "category": info.get("category"),
                        "company": info.get("founder") or None,
                        "price": info.get("price"),
                        "daily_return": info.get("daily_return"),
                        "weekly_return": weekly_return,
                        "monthly_return": info.get("return_1m"),
                        "three_month_return": info.get("return_3m"),
                        "six_month_return": info.get("return_6m"),
                        "ytd_return": info.get("return_ytd"),
                        "one_year_return": info.get("return_1y"),
                        "three_year_return": info.get("return_3y"),
                        "five_year_return": info.get("return_5y"),
                        "total_assets": info.get("fund_size"),
                        "investor_count": info.get("investor_count"),
                        "custom_return": custom_return
                    })
            except Exception as e:
                warnings.append(f"{fund_code}: {str(e)}")
                logger.warning(f"Error fetching fund {fund_code}: {e}")

        if not funds:
            raise DataNotAvailableError("; ".join(warnings) or "No fund codes given")
        return {
            "metadata": self._create_metadata(
                MarketType.FUND, fund_codes, source,
                successful=len(funds), failed=len(fund_codes) - len(funds),
                warnings=warnings
            ),
            "funds": funds,
            "comparison_date": comparison_date
        }

    # --- Macro Data (Phase 6) ---

    async def get_macro_data(
        self,
        data_type: str,  # inflation, calculate
        inflation_type: Optional[str] = None,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        start_year: Optional[int] = None,
        start_month: Optional[int] = None,
        end_year: Optional[int] = None,
        end_month: Optional[int] = None,
        basket_value: float = 100.0,
        limit: Optional[int] = None,
        *,
        region: str = "tr",
    ) -> Dict[str, Any]:
        """Inflation data for Turkey, the US, or the euro area. Returns raw dict.

        `region` is keyword-only on purpose: adding it positionally would
        reinterpret an existing get_macro_data("inflation", "ufe") call.
        """
        if region not in ("tr", "us", "eu"):
            raise ValueError(f"Unknown region '{region}'. Supported: tr, us, eu.")

        if region in ("us", "eu"):
            return await self._get_macro_data_global(
                region=region,
                data_type=data_type,
                inflation_type=inflation_type,
                start_date=start_date,
                end_date=end_date,
                start_year=start_year,
                start_month=start_month,
                end_year=end_year,
                end_month=end_month,
                basket_value=basket_value,
                limit=limit,
            )

        return await self._get_macro_data_tr(
            data_type=data_type,
            inflation_type=inflation_type or "tufe",
            start_date=start_date,
            end_date=end_date,
            start_year=start_year,
            start_month=start_month,
            end_year=end_year,
            end_month=end_month,
            basket_value=basket_value,
            limit=limit,
        )

    async def _get_macro_data_global(
        self,
        region: str,
        data_type: str,
        inflation_type: Optional[str],
        start_date: Optional[str],
        end_date: Optional[str],
        start_year: Optional[int],
        start_month: Optional[int],
        end_year: Optional[int],
        end_month: Optional[int],
        basket_value: float,
        limit: Optional[int],
    ) -> Dict[str, Any]:
        """US CPI-U / euro-area HICP via FredCpiProvider."""
        from providers.fred_cpi_provider import FredCpiProvider

        if not hasattr(self, "_fred_provider"):
            self._fred_provider = FredCpiProvider()
        p = self._fred_provider

        # Rejected, not ignored: US/EU publish only a headline index, and a caller
        # who asked for PPI should learn they did not get it.
        if inflation_type is not None:
            raise ValueError(
                f"inflation_type is not supported for region='{region}': only a "
                f"headline consumer price index is published "
                f"({'CPI-U' if region == 'us' else 'HICP'}). Omit the parameter, "
                f"or use region='tr' for the TÜFE/ÜFE distinction."
            )

        spec = FredCpiProvider.SERIES[region]
        for year in (start_year, end_year):
            if year is not None and year < spec.start_year:
                raise ValueError(
                    f"The {region.upper()} series starts in {spec.start_year}; "
                    f"{year} is before it."
                )

        if data_type == "inflation":
            payload = await p.get_inflation_data(
                region=region,
                start_date=start_date,
                end_date=end_date,
                limit=limit,
            )
            payload["calculation"] = None
        elif data_type == "calculate":
            if not all([start_year, start_month, end_year, end_month]):
                raise ValueError(
                    "calculate mode requires start_year, start_month, end_year "
                    "and end_month."
                )
            payload = await p.calculate_inflation(
                region=region,
                start_year=start_year,
                start_month=start_month,
                end_year=end_year,
                end_month=end_month,
                basket_value=basket_value,
            )
            payload["inflation_data"] = None
        else:
            raise ValueError(
                f"Unknown data_type '{data_type}'. Supported: inflation, calculate."
            )

        payload["metadata"] = self._create_metadata(
            MarketType.FX, [data_type], payload["source"]
        )
        payload["data_type"] = data_type
        payload["inflation_type"] = None
        return payload

    async def _get_macro_data_tr(
        self,
        data_type: str,
        inflation_type: str,
        start_date: Optional[str],
        end_date: Optional[str],
        start_year: Optional[int],
        start_month: Optional[int],
        end_year: Optional[int],
        end_month: Optional[int],
        basket_value: float,
        limit: Optional[int],
    ) -> Dict[str, Any]:
        """Turkish TÜFE/ÜFE via TCMB. Returns raw dict."""
        source = "tcmb"
        inflation_data = None
        calculation = None

        if data_type == "inflation":
            result = await self._client.get_turkiye_enflasyon(
                inflation_type=inflation_type,
                start_date=start_date,
                end_date=end_date,
                limit=limit
            )

            # TcmbProvider swallows exceptions into an error-bearing object.
            # Reporting that as a successful empty response would tell the caller
            # "TÜFE exists and has no data", which is false.
            if result is None or getattr(result, "error_message", None):
                raise DataNotAvailableError(
                    f"TCMB inflation data unavailable: "
                    f"{getattr(result, 'error_message', 'no response')}"
                )
            if not getattr(result, "data", None):
                raise DataNotAvailableError(
                    "TCMB returned no inflation rows for the requested range."
                )

            inflation_data = []
            for d in result.data:
                inflation_data.append({
                    "date": d.tarih,
                    "rate": d.yillik_enflasyon or 0.0,
                    "change": d.aylik_enflasyon,
                    "cumulative": None
                })

        elif data_type == "calculate":
            if not all([start_year, start_month, end_year, end_month]):
                raise ValueError(
                    "calculate mode requires start_year, start_month, end_year "
                    "and end_month."
                )
            if basket_value <= 0:
                raise ValueError("basket_value must be greater than 0.")

            result = await self._client.calculate_inflation(
                start_year=start_year,
                start_month=start_month,
                end_year=end_year,
                end_month=end_month,
                basket_value=basket_value
            )

            # The error object still carries a `yeni_sepet_degeri` attribute (an
            # empty string), so a hasattr check passes and the falsy value
            # silently becomes "prices did not move". Check the error field.
            if result is None or getattr(result, "error_message", None):
                raise DataNotAvailableError(
                    f"TCMB inflation calculation failed: "
                    f"{getattr(result, 'error_message', 'no response')}"
                )
            if not result.yeni_sepet_degeri:
                raise DataNotAvailableError(
                    "TCMB returned an empty calculation for the requested period."
                )

            final_value = parse_tcmb_number(result.yeni_sepet_degeri)
            total_change = parse_tcmb_number(result.toplam_degisim) or 0.0
            cumulative = (total_change / basket_value) * 100
            period_months = result.toplam_yil * 12 + result.toplam_ay

            calculation = {
                "start_period": f"{start_year}-{start_month:02d}",
                "end_period": f"{end_year}-{end_month:02d}",
                "initial_value": basket_value,
                "final_value": final_value,
                "cumulative_inflation": cumulative,
                "period_months": period_months,
                "start_index": parse_tcmb_number(result.ilk_yil_tufe),
                "end_index": parse_tcmb_number(result.son_yil_tufe),
                "annualized_compound_change": parse_tcmb_number(
                    result.ortalama_yillik_enflasyon
                ),
            }

        return {
            "metadata": self._create_metadata(MarketType.FX, [data_type], source),
            "data_type": data_type,
            "region": "tr",
            "currency": "TRY",
            "source": "TCMB",
            "inflation_type": inflation_type if data_type == "inflation" else None,
            "inflation_data": inflation_data,
            "calculation": calculation
        }

    # --- TCMB EVDS (Elektronik Veri Dağıtım Sistemi) ---

    async def get_evds_data(
        self,
        action: str,
        category_id: Optional[int] = None,
        datagroup_code: Optional[str] = None,
        keyword: Optional[str] = None,
        scope: Optional[str] = "all",
        lang: Optional[str] = "TR",
        series_code: Optional[str] = None,
        series_codes: Optional[List[str]] = None,
        period: Optional[str] = "1y",
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        frequency: Optional[str] = None,
        aggregation: Optional[str] = None,
        formula: Optional[str] = "level",
        decimals: Optional[int] = None,
        dashboard_name: Optional[str] = None,
        dashboard_id: Optional[str] = None,
        limit: Optional[int] = 100,
    ) -> Dict[str, Any]:
        """Route a get_evds_data call to BorsapyEVDSProvider. Returns raw dict."""
        from providers.borsapy_evds_provider import BorsapyEVDSProvider

        if not hasattr(self, "_evds_provider"):
            self._evds_provider = BorsapyEVDSProvider()
        p = self._evds_provider

        if action == "categories":
            payload = await p.get_categories()
        elif action == "datagroups":
            if category_id is None:
                raise ValueError("category_id is required for action='datagroups'")
            payload = await p.get_datagroups(category_id, limit)
        elif action == "series_list":
            if not datagroup_code:
                raise ValueError("datagroup_code is required for action='series_list'")
            payload = await p.get_series_list(datagroup_code, limit)
        elif action == "search":
            if not keyword:
                raise ValueError("keyword is required for action='search'")
            payload = await p.search(keyword, scope or "all", lang or "TR", limit)
        elif action == "search_server":
            if not keyword:
                raise ValueError("keyword is required for action='search_server'")
            payload = await p.search_server(keyword, limit)
        elif action == "series_info":
            if not series_code:
                raise ValueError("series_code is required for action='series_info'")
            payload = await p.get_series_info(series_code)
        elif action == "dashboards":
            payload = await p.list_dashboards()
        elif action == "dashboard":
            payload = await p.get_dashboard(name=dashboard_name, dashboard_id=dashboard_id)
        elif action == "series":
            if not series_code:
                raise ValueError("series_code is required for action='series'")
            payload = await p.get_series(
                series_code,
                period=period,
                start_date=start_date,
                end_date=end_date,
                frequency=frequency,
                aggregation=aggregation,
                formula=formula,
                decimals=decimals,
                limit=limit,
            )
        elif action == "multi_series":
            if not series_codes:
                raise ValueError("series_codes is required for action='multi_series'")
            payload = await p.get_multi_series(
                series_codes,
                period=period,
                start_date=start_date,
                end_date=end_date,
                frequency=frequency,
                aggregation=aggregation,
                formula=formula,
                decimals=decimals,
                limit=limit,
            )
        elif action == "datagroup_data":
            if not datagroup_code:
                raise ValueError("datagroup_code is required for action='datagroup_data'")
            payload = await p.get_datagroup_data(
                datagroup_code,
                period=period,
                start_date=start_date,
                end_date=end_date,
                frequency=frequency,
                aggregation=aggregation,
                formula=formula,
                decimals=decimals,
                limit=limit,
            )
        else:
            raise ValueError(f"Unknown EVDS action: {action}")

        return {
            "metadata": self._create_metadata(MarketType.FX, [action], "tcmb_evds"),
            "action": action,
            **payload,
        }

    # --- Screener Help (Phase 7) ---

    async def get_screener_help(
        self,
        market: MarketType
    ) -> Dict[str, Any]:
        """Get screener help with presets and filter documentation. Returns raw dict."""
        def as_text(filters: Any) -> Optional[str]:
            return json.dumps(filters, ensure_ascii=False) if filters else None

        if market == MarketType.BIST:
            source, docs = "isyatirim", self._client.bist_screener.documentation()
            presets, filters, examples = docs["presets"], docs["filters"], docs["examples"]
            notes = [
                "gt and lt are inclusive. A stock without a value for a field never matches a "
                "filter on it.",
            ]
        else:
            source, provider = "yfscreen", self._client.yfscreen_provider
            presets = [
                {"name": name, "security_type": p.get("security_type", "equity"),
                 "description": p["description"], "filters": p["filters"]}
                for name, p in provider.PRESET_FILTERS.items()
            ]
            filters = await run_blocking(provider.documented_fields)
            docs = provider.get_filter_documentation()
            examples = [as_text(e) for e in docs["examples"].values()]
            notes = [
                f"Sectors: {', '.join(docs['sectors'])}.",
                "Percentages are plain numbers (5 means 5%). region=us is added by itself. "
                "For etf and mutualfund pass security_type.",
            ]

        return {
            "metadata": self._create_metadata(market, ["help"], source, warnings=notes),
            "market": market.value,
            "presets": [{**p, "filters": as_text(p.get("filters"))} for p in presets],
            "filters": filters,
            "operators": ["eq", "gt", "lt", "btwn"],
            "example_custom_filters": examples,
        }

    # --- Regulations (Phase 9) ---

    async def get_regulations(
        self,
        regulation_type: str = "fund"
    ) -> Dict[str, Any]:
        """Get Turkish financial regulations. Returns raw dict."""
        source = "mevzuat"
        items = []
        last_updated = None

        if regulation_type == "fund":
            result = await self._client.get_fon_mevzuati()

            if result:
                content = result.icerik if hasattr(result, 'icerik') and result.icerik else ""
                title = result.baslik if hasattr(result, 'baslik') and result.baslik else "Yatirim Fonlarina Iliskin Rehber"
                if content:
                    items.append({
                        "title": title,
                        "content": content[:2000] + "..." if len(content) > 2000 else content,
                        "category": "SPK Fund Regulation"
                    })
                last_updated = result.son_guncelleme if hasattr(result, 'son_guncelleme') else None

        return {
            "metadata": self._create_metadata(MarketType.FUND, [regulation_type], source),
            "regulation_type": regulation_type,
            "items": items,
            "last_updated": last_updated
        }


# Global router instance
market_router = MarketRouter()
