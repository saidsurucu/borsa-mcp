"""
Borsapy FX Provider
Primary provider for currency, precious metals, and commodity data via borsapy library.
WTI comes from Yahoo Finance; diesel, gasoline and LPG from the legacy doviz.com scraper.
"""
import logging
import httpx
from typing import Optional
from datetime import datetime, timedelta
import borsapy as bp

from models import (
    DovizcomGuncelSonucu, DovizcomDakikalikSonucu, DovizcomArsivSonucu,
    DovizcomVarligi, DovizcomOHLCVarligi
)
from .dovizcom_legacy_provider import DovizcomProvider as LegacyProvider
from .blocking import run_blocking
from .canonical_series import resolve_fx_asset

logger = logging.getLogger(__name__)


class BorsapyFXProvider:
    """Currency, metals, and commodities via borsapy FX class with legacy fallback."""

    # Assets that require legacy dovizcom fallback (not available in borsapy)
    FALLBACK_ASSETS = {"diesel", "gasoline", "lpg"}

    # Served from Yahoo Finance futures. doviz.com's API now answers 401 for WTI.
    YAHOO_ASSETS = {"WTI"}

    # Map old asset names to borsapy names
    ASSET_MAPPING = {
        # Major currencies (direct mapping)
        "USD": "USD",
        "EUR": "EUR",
        "GBP": "GBP",
        "JPY": "JPY",
        "CHF": "CHF",
        "CAD": "CAD",
        "AUD": "AUD",

        # Turkish precious metals
        "gram-altin": "gram-altin",
        "gumus": "gram-gumus",  # Renamed in borsapy

        # International precious metals
        "ons": "ons-altin",  # Renamed in borsapy
        "XAG-USD": "XAG-USD",
        "XPT-USD": "gram-platin",  # Different naming in borsapy
        "XPD-USD": "XPD-USD",

        # Energy
        "BRENT": "BRENT",
    }

    # Supported assets (including legacy fallback)
    SUPPORTED_ASSETS = {
        # Major Currencies
        "USD": "USD",
        "EUR": "EUR",
        "GBP": "GBP",
        "JPY": "JPY",
        "CHF": "CHF",
        "CAD": "CAD",
        "AUD": "AUD",

        # Turkish Precious Metals (TRY-based)
        "gram-altin": "Gram Altın",
        "gumus": "Gümüş",

        # International Precious Metals (USD-based)
        "ons": "Ons Altın (USD)",
        "XAG-USD": "Gümüş (USD)",
        "XPT-USD": "Platin (USD)",
        "XPD-USD": "Paladyum (USD)",

        # Energy Commodities
        "BRENT": "Brent Petrol",
        "WTI": "WTI Petrol",

        # Fuel Prices (TRY-based) - Legacy fallback
        "diesel": "Motorin",
        "gasoline": "Benzin",
        "lpg": "LPG"
    }

    def __init__(self, http_client: httpx.AsyncClient):
        """Initialize with HTTP client for legacy provider."""
        self._http_client = http_client
        self._legacy_provider: Optional[LegacyProvider] = None

    def _get_legacy_provider(self) -> LegacyProvider:
        """Lazy initialization of legacy provider."""
        if self._legacy_provider is None:
            self._legacy_provider = LegacyProvider(self._http_client)
        return self._legacy_provider

    def _get_borsapy_asset(self, asset: str) -> str:
        """The provider-side name for our asset code.

        Delegates to canonical_series.resolve_fx_asset, which is the one place
        allowed to say what a symbol is. ASSET_MAPPING used to answer this, and it
        mapped XPT-USD (platinum per ounce, USD) onto gram-platin (per gram, TRY) —
        so the same symbol resolved to different assets depending on which tool you
        called. Unknown symbols fall through unchanged so borsapy can reject them
        with its own message.
        """
        try:
            return resolve_fx_asset(asset).provider_symbol
        except ValueError:
            return asset

    @staticmethod
    def _currency_of(asset: str) -> str:
        """The asset's true quote currency, from the registry."""
        try:
            return resolve_fx_asset(asset).currency
        except ValueError:
            return "TRY"   # legacy fuel assets (diesel, lpg, ...) are lira-priced

    @staticmethod
    async def _run_sync(fn, *args, **kwargs):
        """Run a blocking borsapy call off the event loop so it doesn't stall the server."""
        return await run_blocking(fn, *args, **kwargs)

    async def _yahoo_history(self, asset: str, **kwargs):
        """Daily bars for an asset canlidoviz does not carry."""
        import yfinance as yf

        ticker = yf.Ticker(resolve_fx_asset(asset).provider_symbol)
        df = await self._run_sync(lambda: ticker.history(auto_adjust=False, **kwargs))
        return df.dropna(subset=["Close"]) if df is not None and not df.empty else df

    async def get_asset_current(self, asset: str) -> DovizcomGuncelSonucu:
        """
        Get current rate/price for an asset.
        Uses borsapy for most assets, Yahoo for WTI, the legacy provider for fuel.
        """
        try:
            # Validate asset
            if asset not in self.SUPPORTED_ASSETS:
                return DovizcomGuncelSonucu(
                    varlik_adi=asset,
                    guncel_deger=None,
                    son_guncelleme=None,
                    error_message=f"Unsupported asset: {asset}. Supported: {list(self.SUPPORTED_ASSETS.keys())}"
                )

            # Use legacy provider for fallback assets
            if asset in self.FALLBACK_ASSETS:
                logger.info(f"Using legacy provider for {asset}")
                return await self._get_legacy_provider().get_asset_current(asset)

            if asset in self.YAHOO_ASSETS:
                df = await self._yahoo_history(asset, period="5d")
                if df is None or df.empty:
                    raise ValueError(f"Yahoo Finance returned no bars for {asset}")
                return DovizcomGuncelSonucu(
                    varlik_adi=asset,
                    guncel_deger=float(df["Close"].iloc[-1]),
                    son_guncelleme=df.index[-1].to_pydatetime().replace(tzinfo=None),
                    birim=self._currency_of(asset),
                    kategori="emtia",
                )

            # Use borsapy for all other assets
            borsapy_asset = self._get_borsapy_asset(asset)
            logger.info(f"Fetching {asset} via borsapy (mapped to: {borsapy_asset})")

            fx = await self._run_sync(bp.FX, borsapy_asset)
            current_data = await self._run_sync(lambda: fx.current)

            # Extract value - borsapy returns dict with 'buy', 'sell', 'last' etc.
            if isinstance(current_data, dict):
                value = current_data.get('last') or current_data.get('sell') or current_data.get('buy')
                update_time = current_data.get('update_time')
            else:
                value = float(current_data) if current_data else None
                update_time = None

            # Category is presentation; currency is fact. The currency comes from the
            # asset registry, never from a membership test — the old branch below read
            # `birim = "TRY" if asset in ["gram-altin", "gumus"] else "USD"`, which
            # labelled ons-altin (an ounce of gold priced in LIRA, ~106,463 TRY) as
            # USD, a 26x error against the real USD ounce.
            if asset in ["USD", "EUR", "GBP", "JPY", "CHF", "CAD", "AUD"]:
                kategori = "doviz"
            elif asset in ["BRENT", "WTI", "gram-altin", "gumus", "ons", "gram-gumus",
                           "gram-platin", "ons-altin", "XAG-USD", "XPT-USD", "XPD-USD"]:
                kategori = "emtia"
            else:
                kategori = "yakit"

            birim = self._currency_of(asset)

            return DovizcomGuncelSonucu(
                varlik_adi=asset,
                guncel_deger=value,
                son_guncelleme=update_time if update_time else datetime.now(),
                birim=birim,
                kategori=kategori,
                error_message=None
            )

        except Exception as e:
            logger.error(f"Error fetching current data for {asset}: {e}")
            return DovizcomGuncelSonucu(
                varlik_adi=asset,
                guncel_deger=None,
                son_guncelleme=None,
                error_message=str(e)
            )

    # Assets with intraday bars in borsapy. Metals have daily data only.
    INTRADAY_ASSETS = {"USD", "EUR", "GBP", "JPY", "CHF", "CAD", "AUD", "BRENT"}

    async def get_asset_daily(self, asset: str, limit: int = 60) -> DovizcomDakikalikSonucu:
        """
        Get minute-by-minute data for an asset (up to 60 data points).
        Uses borsapy intraday bars for currencies and Brent.
        Falls back to legacy provider for other assets.
        """
        try:
            # Validate asset
            if asset not in self.SUPPORTED_ASSETS:
                return DovizcomDakikalikSonucu(
                    varlik_adi=asset,
                    veri_noktalari=[],
                    veri_sayisi=0,
                    error_message=f"Unsupported asset: {asset}"
                )

            # Use legacy provider for fallback assets (fuel prices)
            if asset in self.FALLBACK_ASSETS:
                logger.info(f"Using legacy provider for {asset} (fallback asset)")
                return await self._get_legacy_provider().get_asset_daily(asset, limit)

            # Check if asset has intraday bars in borsapy
            if asset not in self.INTRADAY_ASSETS:
                logger.info(f"Asset {asset} doesn't support intraday, using legacy provider")
                return await self._get_legacy_provider().get_asset_daily(asset, limit)

            # Use borsapy with interval parameter (intraday bars)
            borsapy_asset = self._get_borsapy_asset(asset)
            logger.info(f"Fetching {asset} minute data via borsapy (mapped to: {borsapy_asset})")

            fx = await self._run_sync(bp.FX, borsapy_asset)
            df = await self._run_sync(lambda: fx.history(period="1d", interval="1m"))

            if df is None or df.empty:
                return DovizcomDakikalikSonucu(
                    varlik_adi=asset,
                    veri_noktalari=[],
                    veri_sayisi=0,
                    error_message="No minute data available"
                )

            # Convert to our model format (Turkish field names)
            data_points = []
            for idx, row in df.tail(limit).iterrows():
                # Handle timezone-aware timestamps
                if hasattr(idx, 'to_pydatetime'):
                    dt = idx.to_pydatetime()
                    # Remove timezone info if present for consistency
                    if dt.tzinfo is not None:
                        dt = dt.replace(tzinfo=None)
                else:
                    dt = idx

                data_points.append(DovizcomVarligi(
                    tarih=dt,
                    deger=float(row['Close'])
                ))

            # Calculate analysis metrics
            values = [dp.deger for dp in data_points]
            en_yuksek = max(values) if values else None
            en_dusuk = min(values) if values else None
            ortalama = sum(values) / len(values) if values else None

            return DovizcomDakikalikSonucu(
                varlik_adi=asset,
                zaman_araligi=f"Son {len(data_points)} dakika",
                veri_noktalari=data_points,
                veri_sayisi=len(data_points),
                baslangic_tarihi=data_points[0].tarih if data_points else None,
                bitis_tarihi=data_points[-1].tarih if data_points else None,
                en_yuksek_deger=en_yuksek,
                en_dusuk_deger=en_dusuk,
                ortalama_deger=ortalama,
                error_message=None
            )

        except Exception as e:
            logger.error(f"Error fetching minute data for {asset}: {e}")
            return DovizcomDakikalikSonucu(
                varlik_adi=asset,
                veri_noktalari=[],
                veri_sayisi=0,
                error_message=str(e)
            )

    async def get_asset_archive(
        self,
        asset: str,
        start_date: str,
        end_date: str
    ) -> DovizcomArsivSonucu:
        """
        Get historical OHLC data for an asset between dates.
        Uses borsapy history with date range for most assets.
        """
        try:
            # Parse dates
            from datetime import datetime as dt_module
            start_dt = dt_module.strptime(start_date, "%Y-%m-%d").date()
            end_dt = dt_module.strptime(end_date, "%Y-%m-%d").date()

            # Validate asset
            if asset not in self.SUPPORTED_ASSETS:
                return DovizcomArsivSonucu(
                    varlik_adi=asset,
                    baslangic_tarihi=start_dt,
                    bitis_tarihi=end_dt,
                    ohlc_verileri=[],
                    veri_sayisi=0,
                    error_message=f"Unsupported asset: {asset}"
                )

            # Use legacy provider for fallback assets
            if asset in self.FALLBACK_ASSETS:
                logger.info(f"Using legacy provider for {asset} historical data")
                return await self._get_legacy_provider().get_asset_archive(asset, start_date, end_date)

            if asset in self.YAHOO_ASSETS:
                # Yahoo's `end` is exclusive; ours is inclusive.
                df = await self._yahoo_history(
                    asset, start=start_date, end=(end_dt + timedelta(days=1)).isoformat()
                )
            else:
                # Use borsapy history with date range
                borsapy_asset = self._get_borsapy_asset(asset)
                logger.info(f"Fetching {asset} historical data via borsapy ({start_date} to {end_date})")

                fx = await self._run_sync(bp.FX, borsapy_asset)
                df = await self._run_sync(lambda: fx.history(start=start_date, end=end_date))

            if df is None or df.empty:
                return DovizcomArsivSonucu(
                    varlik_adi=asset,
                    baslangic_tarihi=start_dt,
                    bitis_tarihi=end_dt,
                    ohlc_verileri=[],
                    veri_sayisi=0,
                    error_message="No historical data available for the specified date range"
                )

            # Convert to our model format (Turkish field names)
            ohlc_data = []
            for idx, row in df.iterrows():
                # Extract date from index
                if hasattr(idx, 'to_pydatetime'):
                    dt = idx.to_pydatetime()
                    tarih = dt.date() if hasattr(dt, 'date') else dt
                elif hasattr(idx, 'date'):
                    tarih = idx.date()
                else:
                    tarih = idx

                ohlc_data.append(DovizcomOHLCVarligi(
                    tarih=tarih,
                    acilis=float(row['Open']) if 'Open' in row else 0.0,
                    en_yuksek=float(row['High']) if 'High' in row else 0.0,
                    en_dusuk=float(row['Low']) if 'Low' in row else 0.0,
                    kapanis=float(row['Close']) if 'Close' in row else 0.0
                ))

            # Calculate technical analysis metrics
            if ohlc_data:
                closes = [d.kapanis for d in ohlc_data]
                highs = [d.en_yuksek for d in ohlc_data]
                lows = [d.en_dusuk for d in ohlc_data]

                en_yuksek_fiyat = max(highs) if highs else None
                en_dusuk_fiyat = min(lows) if lows else None

                # Calculate return
                if closes[0] and closes[-1]:
                    toplam_getiri = ((closes[-1] - closes[0]) / closes[0]) * 100
                else:
                    toplam_getiri = None

                # Determine trend
                if toplam_getiri:
                    if toplam_getiri > 1:
                        trend_yonu = "yukselis"
                    elif toplam_getiri < -1:
                        trend_yonu = "dusulis"
                    else:
                        trend_yonu = "yatay"
                else:
                    trend_yonu = None

                # Determine market type
                if asset in ["USD", "EUR", "GBP", "JPY", "CHF", "CAD", "AUD"]:
                    piyasa_tipi = "doviz"
                elif asset in ["gram-altin", "gumus", "ons", "XAG-USD", "XPT-USD", "XPD-USD"]:
                    piyasa_tipi = "kiymetli_maden"
                elif asset in ["BRENT", "WTI"]:
                    piyasa_tipi = "enerji"
                else:
                    piyasa_tipi = "yakit"
            else:
                en_yuksek_fiyat = None
                en_dusuk_fiyat = None
                toplam_getiri = None
                trend_yonu = None
                piyasa_tipi = None

            return DovizcomArsivSonucu(
                varlik_adi=asset,
                baslangic_tarihi=start_dt,
                bitis_tarihi=end_dt,
                ohlc_verileri=ohlc_data,
                veri_sayisi=len(ohlc_data),
                trend_yonu=trend_yonu,
                en_yuksek_fiyat=en_yuksek_fiyat,
                en_dusuk_fiyat=en_dusuk_fiyat,
                toplam_getiri=toplam_getiri,
                piyasa_tipi=piyasa_tipi,
                # Not hardcoded: BRENT, XAG-USD, XPD-USD and XPT-USD are USD-quoted,
                # and claiming TRY for them made the archive result lie about its
                # own units.
                referans_para_birimi=self._currency_of(asset),
                error_message=None
            )

        except Exception as e:
            logger.error(f"Error fetching historical data for {asset}: {e}")
            return DovizcomArsivSonucu(
                varlik_adi=asset,
                ohlc_verileri=[],
                veri_sayisi=0,
                error_message=str(e)
            )
