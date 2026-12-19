"""
Markkinaympäristön ja sektorin yleiskunto, ETF-mappaus, uutislinkit
sekä 3 kohdan manuaalinen tarkistuslista ostoraportteihin.
"""

from dataclasses import dataclass
from datetime import date
import math
from typing import Optional
from urllib.parse import quote, quote_plus


SEMICONDUCTOR_TICKERS: set[str] = {
    "NVDA", "AMD", "INTC", "AVGO", "QCOM", "TXN", "MU", "AMAT", "LRCX", "KLAC",
    "ASML", "TSM", "2330.TW", "005930.KS", "000660.KS", "8035.T", "6857.T",
    "MRVL", "ADI", "NXPI", "ON", "MCHP", "ARM", "MPWR",
}

SECTOR_ETF_MAP: dict[str, tuple[str, str]] = {
    "technology": ("XLK", "Teknologia (XLK)"),
    "healthcare": ("XLV", "Terveydenhuolto (XLV)"),
    "health care": ("XLV", "Terveydenhuolto (XLV)"),
    "financial services": ("XLF", "Rahoitus (XLF)"),
    "financials": ("XLF", "Rahoitus (XLF)"),
    "consumer cyclical": ("XLY", "Kulutustavarat / syklinen (XLY)"),
    "consumer discretionary": ("XLY", "Kulutustavarat / syklinen (XLY)"),
    "industrials": ("XLI", "Teollisuus (XLI)"),
    "energy": ("XLE", "Energia (XLE)"),
    "communication services": ("XLC", "Viestintäpalvelut (XLC)"),
    "consumer defensive": ("XLP", "Päivittäistavarat (XLP)"),
    "consumer staples": ("XLP", "Päivittäistavarat (XLP)"),
    "utilities": ("XLU", "Yhdyskuntapalvelut (XLU)"),
    "real estate": ("XLRE", "Kiinteistöt (XLRE)"),
    "basic materials": ("XLB", "Perusteollisuus (XLB)"),
    "materials": ("XLB", "Perusteollisuus (XLB)"),
}


@dataclass
class IndexTrend:
    symbol: str
    price: Optional[float] = None
    sma50: Optional[float] = None
    sma200: Optional[float] = None
    above_sma50: Optional[bool] = None
    above_sma200: Optional[bool] = None
    pct_vs_sma50: Optional[float] = None
    pct_vs_sma200: Optional[float] = None
    return_1m_pct: Optional[float] = None


@dataclass
class MarketContext:
    spy: Optional[IndexTrend] = None
    qqq: Optional[IndexTrend] = None
    vix: Optional[float] = None
    sector_etf_symbol: Optional[str] = None
    sector_etf_label: str = "ei saatavilla"
    sector_etf: Optional[IndexTrend] = None


def _finite_float(val) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def resolve_sector_etf(
    ticker: str,
    sector: Optional[str] = None,
    industry: Optional[str] = None,
) -> tuple[Optional[str], str]:
    """Palauttaa (ETF-symboli, suomenkielinen nimi) osakkeen tickerin, sektorin tai toimialan perusteella."""
    sym = (ticker or "").strip().upper()
    ind_low = (industry or "").strip().lower()
    if sym in SEMICONDUCTOR_TICKERS or "semiconductor" in ind_low:
        return "SOXX", "Puolijohteet (SOXX)"

    sec_low = (sector or "").strip().lower()
    if sec_low in SECTOR_ETF_MAP:
        return SECTOR_ETF_MAP[sec_low]
    return None, "ei saatavilla"


def _extract_closes(df, symbol: str) -> list[float]:
    """Poimii päätöskurssilistan yfinance DataFramesta turvallisesti (yksi- ja monitasoinen otsikko)."""
    if df is None or getattr(df, "empty", True):
        return []
    series = None
    try:
        if getattr(df.columns, "nlevels", 1) > 1:
            lvl0 = list(df.columns.get_level_values(0))
            lvl1 = list(df.columns.get_level_values(1))
            if "Close" in lvl0:
                sub = df["Close"]
                series = sub[symbol] if (hasattr(sub, "columns") and symbol in sub.columns) else sub.iloc[:, 0]
            elif symbol in lvl0:
                sub = df[symbol]
                series = sub["Close"] if (hasattr(sub, "columns") and "Close" in sub.columns) else None
            elif "Close" in lvl1:
                series = df.xs("Close", axis=1, level=1).iloc[:, 0]
        elif "Close" in df.columns:
            series = df["Close"]
    except Exception:
        return []

    if series is None:
        return []
    closes: list[float] = []
    try:
        for val in series.dropna().tolist():
            num = _finite_float(val)
            if num is not None and num > 0:
                closes.append(num)
    except Exception:
        return []
    return closes


def compute_index_trend_from_closes(symbol: str, closes: list[float]) -> IndexTrend:
    """Laskee hinnan, SMA50/SMA200-trendit ja 1 kk kehityksen (~21 kaupankäyntipäivää)."""
    valid = [c for c in closes if _finite_float(c) is not None and c > 0]
    if not valid:
        return IndexTrend(symbol=symbol)

    price = round(valid[-1], 2)
    sma50 = round(sum(valid[-50:]) / 50.0, 2) if len(valid) >= 50 else None
    sma200 = round(sum(valid[-200:]) / 200.0, 2) if len(valid) >= 200 else None

    above_sma50 = (price > sma50) if (sma50 is not None and sma50 > 0) else None
    above_sma200 = (price > sma200) if (sma200 is not None and sma200 > 0) else None
    pct_vs_sma50 = round(((price - sma50) / sma50) * 100.0, 2) if (sma50 is not None and sma50 > 0) else None
    pct_vs_sma200 = round(((price - sma200) / sma200) * 100.0, 2) if (sma200 is not None and sma200 > 0) else None

    return_1m_pct = None
    if len(valid) >= 22 and valid[-22] > 0:
        return_1m_pct = round(((price - valid[-22]) / valid[-22]) * 100.0, 2)

    return IndexTrend(
        symbol=symbol,
        price=price,
        sma50=sma50,
        sma200=sma200,
        above_sma50=above_sma50,
        above_sma200=above_sma200,
        pct_vs_sma50=pct_vs_sma50,
        pct_vs_sma200=pct_vs_sma200,
        return_1m_pct=return_1m_pct,
    )


class MarketContextProvider:
    """Hakee ja välimuistittaa SPY, QQQ, VIX ja sektori-ETF-tiedot yhden ajon ajaksi."""

    def __init__(self, downloader=None):
        self._downloader = downloader
        self._cache: dict[str, Optional[IndexTrend]] = {}
        self._vix: Optional[float] = None
        self._vix_loaded = False

    def _download(self, symbol: str, period: str = "1y"):
        if self._downloader is not None:
            return self._downloader(symbol, period)
        import yfinance as yf
        return yf.download(
            symbol,
            period=period,
            interval="1d",
            auto_adjust=False,
            progress=False,
        )

    def get_index_trend(self, symbol: str) -> Optional[IndexTrend]:
        sym = (symbol or "").strip().upper()
        if not sym:
            return None
        if sym in self._cache:
            return self._cache[sym]
        try:
            df = self._download(sym, period="1y")
            closes = _extract_closes(df, sym)
            trend = compute_index_trend_from_closes(sym, closes) if closes else None
        except Exception:
            trend = None
        self._cache[sym] = trend
        return trend

    def get_spy_price(self) -> Optional[float]:
        spy = self.get_index_trend("SPY")
        return spy.price if spy is not None else None

    def get_vix(self) -> Optional[float]:
        if self._vix_loaded:
            return self._vix
        self._vix_loaded = True
        try:
            df = self._download("^VIX", period="1mo")
            closes = _extract_closes(df, "^VIX")
            self._vix = round(closes[-1], 2) if closes else None
        except Exception:
            self._vix = None
        return self._vix

    def get_context_for_stock(
        self,
        ticker: str,
        sector: Optional[str] = None,
        industry: Optional[str] = None,
    ) -> MarketContext:
        etf_sym, etf_label = resolve_sector_etf(ticker, sector=sector, industry=industry)
        sector_trend = self.get_index_trend(etf_sym) if etf_sym else None
        return MarketContext(
            spy=self.get_index_trend("SPY"),
            qqq=self.get_index_trend("QQQ"),
            vix=self.get_vix(),
            sector_etf_symbol=etf_sym,
            sector_etf_label=etf_label,
            sector_etf=sector_trend,
        )


def _format_sma_status(above: Optional[bool], pct_diff: Optional[float], label: str) -> str:
    if above is None or pct_diff is None:
        return f"{label}: ei saatavilla"
    direction = "yli" if above else "alle"
    return f"{direction} {label} ({pct_diff:+.1f} %)"


def _format_vix_regime(vix: Optional[float]) -> str:
    if vix is None:
        return "ei saatavilla"
    if vix < 15.0:
        regime = "matala"
    elif vix < 20.0:
        regime = "normaali"
    elif vix < 30.0:
        regime = "kohonnut"
    else:
        regime = "korkea"
    return f"{vix:.1f} ({regime})"


def _format_index_row(label: str, trend: Optional[IndexTrend]) -> str:
    if trend is None or trend.price is None:
        return f"| {label} | ei saatavilla | ei saatavilla |"
    sma50_txt = _format_sma_status(trend.above_sma50, trend.pct_vs_sma50, "SMA50")
    sma200_txt = _format_sma_status(trend.above_sma200, trend.pct_vs_sma200, "SMA200")
    return f"| {label} | {trend.price:.2f} $ | {sma50_txt}, {sma200_txt} |"


def format_market_environment_markdown(ctx: Optional[MarketContext]) -> list[str]:
    """Muotoilee raporttisivun yläosan 'Markkinaympäristö'-osion Markdown-riveiksi."""
    lines = [
        "## Markkinaympäristö",
        "",
        "| Mittari | Taso | Trendi / Tila |",
        "| :--- | :--- | :--- |",
    ]
    if ctx is None:
        lines.extend([
            "| S&P 500 (SPY) | ei saatavilla | ei saatavilla |",
            "| Nasdaq 100 (QQQ) | ei saatavilla | ei saatavilla |",
            "| VIX (volatiliteetti) | ei saatavilla | ei saatavilla |",
            "| Sektori-ETF | ei saatavilla | ei saatavilla |",
            "",
        ])
        return lines

    lines.append(_format_index_row("S&P 500 (SPY)", ctx.spy))
    lines.append(_format_index_row("Nasdaq 100 (QQQ)", ctx.qqq))

    vix_txt = _format_vix_regime(ctx.vix)
    vix_level = f"{ctx.vix:.1f}" if ctx.vix is not None else "ei saatavilla"
    vix_state = vix_txt.split("(", 1)[1].rstrip(")") if ("(" in vix_txt) else "ei saatavilla"
    lines.append(f"| VIX (volatiliteetti) | {vix_level} | {vix_state} |")

    etf_name = ctx.sector_etf_label if ctx.sector_etf_symbol else "ei saatavilla"
    etf = ctx.sector_etf
    if etf is None or etf.price is None:
        lines.append(f"| Sektori-ETF: {etf_name} | ei saatavilla | ei saatavilla |")
    else:
        ret1m = f"1 kk: {etf.return_1m_pct:+.1f} %" if etf.return_1m_pct is not None else "1 kk: ei saatavilla"
        sma50_txt = _format_sma_status(etf.above_sma50, etf.pct_vs_sma50, "SMA50")
        lines.append(f"| Sektori-ETF: {etf_name} | {etf.price:.2f} $ | {ret1m}, {sma50_txt} |")

    lines.append("")
    return lines


def build_news_links(ticker: str, name: Optional[str] = None) -> tuple[str, str]:
    """Palauttaa suorat uutislinkit: (Yahoo Finance, Google News)."""
    sym = (ticker or "").strip().upper()
    yahoo_url = f"https://finance.yahoo.com/quote/{quote(sym, safe='.-')}/news/"
    query = f"{sym} stock news" if not name else f"{sym} {name} stock news"
    google_url = f"https://news.google.com/search?q={quote_plus(query)}"
    return yahoo_url, google_url


def describe_earnings_proximity(
    next_earnings_date: Optional[str],
    today_local: date,
) -> tuple[Optional[bool], str]:
    """Arvioi, onko tulosjulkistus seuraavan 5 päivän sisällä ISO-päivämäärän perusteella."""
    if not next_earnings_date:
        return None, "ei saatavilla — tarkista yhtiön sijoittajasivuilta"
    try:
        earn_date = date.fromisoformat(str(next_earnings_date).strip()[:10])
    except ValueError:
        return None, "ei saatavilla — tarkista yhtiön sijoittajasivuilta"

    days = (earn_date - today_local).days
    formatted = earn_date.strftime("%d.%m.%Y")
    if days < 0:
        return None, "ei saatavilla — tarkista yhtiön sijoittajasivuilta"
    if days <= 5:
        return True, f"⚠️ KYLLÄ — {formatted} ({days} pv päästä)"
    return False, f"Ei — seuraava arvioitu {formatted} ({days} pv päästä)"


def format_news_and_checklist_markdown(
    ticker: str,
    name: str,
    next_earnings_date: Optional[str],
    today_local: date,
) -> list[str]:
    """Muotoilee raporttisivun lopun uutislinkit ja 3 kohdan manuaalisen tarkistuslistan."""
    yahoo_url, google_url = build_news_links(ticker, name)
    _, earnings_txt = describe_earnings_proximity(next_earnings_date, today_local)
    return [
        "## Uutislinkit ja 3 kohdan tarkistuslista",
        "",
        f"- **Yahoo Finance -uutiset:** [{ticker} Yahoo Finance]({yahoo_url})",
        f"- **Google News -haku:** [{ticker} Google News]({google_url})",
        "",
        "### Manuaalinen tarkistuslista ennen päätöstä",
        "",
        "1. [ ] **Miksi kurssi on nykyisellä tasolla?** (Tilapäinen dippi vai pysyvä muutos kasvuun/kannattavuuteen?)",
        f"2. [ ] **Onko tulosjulkistus seuraavan 5 päivän sisällä?** *(Seuraava tulosjulkistus: {earnings_txt})*",
        "3. [ ] **Onko uutisissa akuuttia laadullista riskiä?** *(vientirajoitukset, hallinto, oikeusjutut, johdon vaihdokset)*",
        "",
    ]
