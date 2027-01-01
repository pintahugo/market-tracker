#!/usr/bin/env python3
"""
Hugo Pinta - Markkinadata & Osakeseuranta
Seuraa valittuja osakkeita ja tulostaa reaaliaikaiset kurssit,
valuaatiokertoimet sekä sijoitussignaalit (aliarvostusanalyysi).
"""

import os
import sys
import json
import math
import re
import subprocess
import time
import random
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from email.header import Header
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Callable, Iterable, Optional
from urllib.parse import quote_plus
import xml.etree.ElementTree as ET
from zoneinfo import ZoneInfo
import requests

from universe import (
    ALL_INDICES,
    ASIA_INDICES,
    INDEX_ALIASES,
    INDEX_CATALOG,
    NORDNET_INDICES,
    canonical_company_key,
    get_full_universe,
    is_nordnet_tradable,
)
from market_tracker.market_context import (
    MarketContext,
    MarketContextProvider,
    format_market_environment_markdown,
    format_news_and_checklist_markdown,
)
from market_tracker.paper_trading import (
    PAPER_TRADES_FILE,
    PAPER_TRADING_REPORT_FILENAME,
    append_exit_warning_to_report,
    classify_exit_reason_key,
    evaluate_exit_warning,
    exit_warning_history_key,
    has_recent_exit_warning_for_reasons,
    latest_buy_alert_date_for_ticker,
    load_paper_trades,
    record_paper_trade,
    save_paper_trades,
    update_paper_trades,
    write_paper_trading_summary,
)

# --- ASETUKSET ---
BUY_SCORE_THRESHOLD = 90
WATCH_SCORE_THRESHOLD = 70
MIN_COVERAGE_FOR_BUY = 75.0
EXCLUDED_TICKERS: set[str] = set()

LOCAL_TZ = ZoneInfo("Europe/Helsinki")
STOCKHOLM_TZ = ZoneInfo("Europe/Stockholm")
COPENHAGEN_TZ = ZoneInfo("Europe/Copenhagen")
OSLO_TZ = ZoneInfo("Europe/Oslo")
EUROPE_TZ = ZoneInfo("Europe/Berlin")
LONDON_TZ = ZoneInfo("Europe/London")
TORONTO_TZ = ZoneInfo("America/Toronto")
US_ET_TZ = ZoneInfo("America/New_York")
TOKYO_TZ = ZoneInfo("Asia/Tokyo")
SEOUL_TZ = ZoneInfo("Asia/Seoul")
HK_TZ = ZoneInfo("Asia/Hong_Kong")
TAIPEI_TZ = ZoneInfo("Asia/Taipei")
SINGAPORE_TZ = ZoneInfo("Asia/Singapore")
HISTORY_FILE = Path("alert_history.json")
FUNDAMENTALS_CACHE_FILE = Path("fundamentals_cache.json")
FUNDAMENTALS_TTL_HOURS = 24.0
DEFAULT_MAX_REFRESH_PER_RUN = 150
BULK_PRICE_CHUNK_SIZE = 50
EVENING_DIGEST_HISTORY_KEY = "__EVENING_DIGEST__"
DEFAULT_NTFY_TOPIC_URL = "https://ntfy.sh/hugo-pinta-markets"
DEFAULT_INDICES = NORDNET_INDICES
BUY_ALERT_COOLDOWN_DAYS = 30
MAX_DAILY_BUY_ALERTS = 3
EXIT_WARNING_COOLDOWN_DAYS = 7
QUIET_HOURS_START = 22  # 22:00–08:59 EET/EEST ei urgent-hälytyksiä
QUIET_HOURS_END = 9
REPORTS_DIR = Path("reports")
DEFAULT_GITHUB_REPO = "pintahugo/market-tracker"
DEFAULT_GITHUB_BRANCH = "main"


# --- TIETORAKENTEET ---
@dataclass
class StockMetrics:
    ticker: str
    name: str
    price: float
    change_pct: float
    pe_current: Optional[float] = None
    pe_forward: Optional[float] = None
    pe_hist_avg: Optional[float] = None
    roe_pct: Optional[float] = None
    net_debt_to_ebitda: Optional[float] = None
    fcf_positive: Optional[bool] = None
    pct_below_52w_high: Optional[float] = None  # Esim. -15.0 = 15 % alle 52v huipun
    above_sma200: Optional[bool] = None
    roic_pct: Optional[float] = None
    ev_to_gross_profit: Optional[float] = None
    currency: Optional[str] = None
    market_cap: Optional[float] = None
    target_price: Optional[float] = None
    recommendation: Optional[str] = None
    dividend_yield: Optional[float] = None
    sector: Optional[str] = None
    fifty_two_high: Optional[float] = None
    fifty_two_low: Optional[float] = None
    sma200: Optional[float] = None
    industry: Optional[str] = None
    next_earnings_date: Optional[str] = None
    revenue_growth_pct: Optional[float] = None
    earnings_growth_pct: Optional[float] = None


@dataclass
class BuyEvaluation:
    signal: str  # "OSTA", "ODOTA", "VÄHENNÄ", "MYY"
    score: int   # 0-100 (suhteellisesti skaalattu saatavilla oleviin mittareihin)
    data_coverage_pct: float
    reasons: list[str] = field(default_factory=list)
    red_flags: list[str] = field(default_factory=list)
    missing_fields: list[str] = field(default_factory=list)

# Määritellään Hugon seuraamat osakkeet (omistuksessa / aktiivisessa seurannassa)
DEFAULT_STOCKS = [
    {"symbol": "NESTE.HE", "name": "Neste Oyj", "exchange": "Helsinki (OMXH)"},
    {"symbol": "UPM.HE", "name": "UPM-Kymmene", "exchange": "Helsinki (OMXH)"},
    {"symbol": "NVDA", "name": "NVIDIA Corporation", "exchange": "NASDAQ"},
    {"symbol": "IREN", "name": "Iren (Iris Energy)", "exchange": "NASDAQ"},
    {"symbol": "NDA-FI.HE", "name": "Nordea Bank Abp", "exchange": "Helsinki (OMXH)"},
    {"symbol": "HUH1V.HE", "name": "Huhtamäki Oyj", "exchange": "Helsinki (OMXH)"},
    {"symbol": "TELIA.ST", "name": "Telia Company", "exchange": "Nasdaq Stockholm"},
    {"symbol": "INTC", "name": "Intel Corporation", "exchange": "NASDAQ"},
]

# Mahdollisuusuniversumi — osakkeet joita screenataan ostomahdollisuuksien varalta.
# Ilmoitus tulee vain jos signaali on riittävän vahva (OSTA NYT).
OPPORTUNITY_STOCKS = [
    {"symbol": "TSM", "name": "Taiwan Semiconductor", "exchange": "NYSE"},
    {"symbol": "ASML", "name": "ASML Holding", "exchange": "NASDAQ"},
    {"symbol": "MSFT", "name": "Microsoft", "exchange": "NASDAQ"},
    {"symbol": "AAPL", "name": "Apple", "exchange": "NASDAQ"},
    {"symbol": "NOKIA.HE", "name": "Nokia Oyj", "exchange": "Helsinki (OMXH)"},
    {"symbol": "FORTUM.HE", "name": "Fortum Oyj", "exchange": "Helsinki (OMXH)"},
    {"symbol": "SAMPO.HE", "name": "Sampo Oyj", "exchange": "Helsinki (OMXH)"},
    {"symbol": "AMD", "name": "AMD", "exchange": "NASDAQ"},
    {"symbol": "BRK-B", "name": "Berkshire Hathaway", "exchange": "NYSE"},
]

def format_currency(val, currency="EUR"):
    if val is None:
        return "N/A"
    curr_symbol = "€" if currency in ["EUR", "eur"] else ("$" if currency in ["USD", "usd"] else currency)
    return f"{val:.2f} {curr_symbol}"

def format_market_cap(val, currency="EUR"):
    if val is None:
        return "N/A"
    curr_symbol = "€" if currency in ["EUR", "eur"] else ("$" if currency in ["USD", "usd"] else currency)
    if val >= 1e12:
        return f"{val / 1e12:.2f} T {curr_symbol}"
    elif val >= 1e9:
        return f"{val / 1e9:.2f} Mrd {curr_symbol}"
    elif val >= 1e6:
        return f"{val / 1e6:.1f} M {curr_symbol}"
    return f"{val:,.0f} {curr_symbol}"

def format_pe(val):
    if val is None or val <= 0:
        return "N/A"
    return f"{val:.1f}"

def format_dividend(val):
    if val is None:
        return "N/A"
    # yfinance >= 0.2.x palauttaa dividendYield-arvon valmiiksi prosentteina (esim. 0.07 = 0.07 %, 3.09 = 3.09 %)
    num = _safe_float(val)
    if num is None:
        return "N/A"
    return f"{num:.2f} %"

def map_recommendation(rec_key):
    """
    Kääntää analyytikoiden konsensus-suosituksen suomeksi:
    OSTA / LISÄÄ / PIDÄ / VÄHENNÄ / MYY
    """
    if not rec_key:
        return ("N/A", "dim")
    
    key = str(rec_key).lower().replace("_", "").replace(" ", "")
    
    if "strongbuy" in key:
        return ("OSTA (Vahva)", "bold green")
    elif "buy" in key:
        return ("OSTA", "bold green")
    elif "outperform" in key or "overweight" in key:
        return ("LISÄÄ", "green")
    elif "hold" in key or "neutral" in key:
        return ("PIDÄ", "yellow")
    elif "underperform" in key or "underweight" in key:
        return ("VÄHENNÄ", "bright_red")
    elif "sell" in key:
        return ("MYY", "bold red")
    
    return (str(rec_key).upper(), "white")

WEEKDAYS_FI = {
    0: "Maanantai",
    1: "Tiistai",
    2: "Keskiviikko",
    3: "Torstai",
    4: "Perjantai",
    5: "Lauantai",
    6: "Sunnuntai"
}

SIGNAL_STYLES = {
    "OSTA": ("🟢 OSTA", "bold green"),
    "ODOTA": ("🟡 ODOTA", "yellow"),
    "VÄHENNÄ": ("🟠 VÄHENNÄ", "bright_red"),
    "MYY": ("🔴 MYY", "bold red"),
}


def format_signal_badge(signal: str) -> tuple[str, str]:
    """Palauttaa signaalille yhtenäisen ikonin ja Rich-värityylin."""
    return SIGNAL_STYLES.get(signal, (signal, "white"))


def _safe_float(val) -> Optional[float]:
    """Muuntaa arvon äärelliseksi liukuluvuksi tai palauttaa None."""
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _latest_statement_value(df, row_names: Iterable[str]) -> Optional[float]:
    """Hakee tuoreimman sarakkeen ensimmäisen kelvollisen arvon yfinance-tilinpäätöstaulukosta."""
    if df is None or getattr(df, "empty", True) or len(df.columns) == 0:
        return None
    latest_col = df.columns[0]
    for name in row_names:
        if name in df.index:
            val = _safe_float(df.loc[name, latest_col])
            if val is not None:
                return val
    return None


def compute_roic_pct(
    ebit: Optional[float],
    tax_rate: Optional[float],
    equity: Optional[float],
    total_debt: Optional[float],
    cash: Optional[float],
) -> Optional[float]:
    """
    Laskee sijoitetun pääoman tuoton (%):
    ROIC = (EBIT * (1 - veroaste)) / (oma pääoma + korollinen velka - kassa) * 100.
    """
    ebit_val = _safe_float(ebit)
    tax_val = _safe_float(tax_rate)
    equity_val = _safe_float(equity)
    debt_val = _safe_float(total_debt)
    cash_val = _safe_float(cash)
    if None in (ebit_val, tax_val, equity_val, debt_val, cash_val):
        return None

    eff_tax = max(0.0, min(0.50, tax_val))
    nopat = ebit_val * (1.0 - eff_tax)
    invested_capital = equity_val + debt_val - cash_val
    if invested_capital <= 0:
        return None
    return round((nopat / invested_capital) * 100.0, 2)


def compute_ev_to_gross_profit(
    market_cap: Optional[float],
    total_debt: Optional[float],
    cash: Optional[float],
    gross_profit: Optional[float],
) -> Optional[float]:
    """
    Laskee arvostuskertoimen EV/GP:
    EV/GP = (markkina-arvo + korollinen velka - kassa) / bruttokate.
    """
    mcap_val = _safe_float(market_cap)
    debt_val = _safe_float(total_debt)
    cash_val = _safe_float(cash)
    gp_val = _safe_float(gross_profit)
    if None in (mcap_val, debt_val, cash_val, gp_val):
        return None
    if mcap_val <= 0 or gp_val <= 0:
        return None

    ev = mcap_val + debt_val - cash_val
    if ev < 0:
        return None
    return round(ev / gp_val, 2)


# --- 1. SEURANTALISTAN SUODATUS ---
def filter_watchlist(tickers: Iterable[str]) -> list[str]:
    return [
        t.strip().upper()
        for t in tickers
        if t and t.strip().upper() not in EXCLUDED_TICKERS
    ]


# --- 2. YHDYSVALTAIN 23/5-SESSIOIDEN TUNNISTUS (MYÖS YÖKAUPPA SALLITTU) ---
def get_us_session_info(now_utc: Optional[datetime] = None) -> tuple[str, bool, bool]:
    """
    Palauttaa (session_kuvaus, sallitaanko_ostohalytys, onko_ohut_likviditeetti).
    Sallii ostohälytyksen kaikissa aktiivisissa kaupankäyntisessioissa
    (viikonloppua ja päivittäistä huoltotaukoa lukuun ottamatta).
    """
    dt_et = (now_utc or datetime.now(ZoneInfo("UTC"))).astimezone(US_ET_TZ)
    if dt_et.weekday() >= 5:
        return "Viikonloppu (markkina kiinni)", False, True

    minutes = dt_et.hour * 60 + dt_et.minute
    if 570 <= minutes <= 960:
        return "Pääsessio (09:30–16:00 ET)", True, False
    if (240 <= minutes < 570) or (960 < minutes <= 1200):
        return "Esi-/Jälkikauppa", True, True
    if minutes >= 1260 or minutes < 240:
        return "Yökauppa (23/5, ohut likviditeetti)", True, True
    return "Huoltotauko (20:00–21:00 ET)", False, True


def _easter_date(year: int) -> date:
    """Laskee läntisen pääsiäispäivän (Anonymous Gregorian -algoritmi, pelkkä stdlib)."""
    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    ell = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * ell) // 451
    month = (h + ell - 7 * m + 114) // 31
    day = ((h + ell - 7 * m + 114) % 31) + 1
    return date(year, month, day)


def _nth_weekday_of_month(year: int, month: int, weekday: int, n: int) -> date:
    first = date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + timedelta(days=offset + (n - 1) * 7)


def _last_weekday_of_month(year: int, month: int, weekday: int) -> date:
    next_month = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
    last_day = next_month - timedelta(days=1)
    offset = (last_day.weekday() - weekday) % 7
    return last_day - timedelta(days=offset)


def _observed_us_holiday(d: date) -> date:
    if d.weekday() == 5:
        return d - timedelta(days=1)
    if d.weekday() == 6:
        return d + timedelta(days=1)
    return d


def is_market_holiday(symbol: str, dt_local: datetime) -> bool:
    """Palauttaa True tavallisina pörssin pyhäpäivinä (USA, Pohjoismaat, Eurooppa, Aasia)."""
    d = dt_local.date()
    y = d.year
    sym = (symbol or "").strip().upper()
    easter = _easter_date(y)
    good_friday = easter - timedelta(days=2)
    easter_monday = easter + timedelta(days=1)

    if sym.endswith((".HE", ".ST", ".CO", ".OL")):
        holidays = {
            date(y, 1, 1), date(y, 12, 24), date(y, 12, 25), date(y, 12, 26), date(y, 12, 31),
            good_friday, easter_monday,
        }
        if sym.endswith(".HE"):
            holidays.add(date(y, 1, 6))
            holidays.add(date(y, 5, 1))
            holidays.add(date(y, 12, 6))
        return d in holidays

    if sym.endswith((".DE", ".PA", ".AS", ".BR", ".SW", ".MI", ".MC", ".L")):
        holidays = {
            date(y, 1, 1), date(y, 12, 25), date(y, 12, 26),
            good_friday, easter_monday,
        }
        if sym.endswith(".DE"):
            holidays.update({date(y, 5, 1), date(y, 12, 24), date(y, 12, 31)})
        return d in holidays

    if sym.endswith(".T"):
        return d in {date(y, 1, 1), date(y, 1, 2), date(y, 1, 3), date(y, 12, 31)}
    if sym.endswith((".HK", ".SI", ".TW", ".TWO", ".KS", ".KQ")):
        return d in {date(y, 1, 1), date(y, 12, 25)}

    # USA (NYSE / NASDAQ) ja Toronto (.TO)
    us_holidays = {
        _observed_us_holiday(date(y, 1, 1)),
        _nth_weekday_of_month(y, 1, 0, 3),   # MLK Day
        _nth_weekday_of_month(y, 2, 0, 3),   # Presidents Day
        good_friday,
        _last_weekday_of_month(y, 5, 0),     # Memorial Day
        _observed_us_holiday(date(y, 6, 19)),  # Juneteenth
        _observed_us_holiday(date(y, 7, 4)),   # Independence Day
        _nth_weekday_of_month(y, 9, 0, 1),   # Labor Day
        _nth_weekday_of_month(y, 11, 3, 4),  # Thanksgiving
        _observed_us_holiday(date(y, 12, 25)),
    }
    return d in us_holidays


def _check_market_session(
    now_utc: Optional[datetime],
    tz: ZoneInfo,
    label_prefix: str,
    open_min: int,
    close_min: int,
    hours_text: str,
    symbol: str = "",
) -> tuple[str, bool, bool]:
    dt_local = (now_utc or datetime.now(ZoneInfo("UTC"))).astimezone(tz)
    if dt_local.weekday() >= 5:
        return f"{label_prefix} viikonloppu (markkina kiinni)", False, True
    if symbol and is_market_holiday(symbol, dt_local):
        return f"{label_prefix} pyhäpäivä (markkina kiinni)", False, True
    minutes = dt_local.hour * 60 + dt_local.minute
    if open_min <= minutes <= close_min:
        return f"{label_prefix} pääsessio ({hours_text})", True, False
    return f"{label_prefix} (markkina kiinni)", False, True


def _check_asian_session(
    now_utc: Optional[datetime],
    tz: ZoneInfo,
    label_prefix: str,
    open_min: int,
    close_min: int,
    hours_text: str,
) -> tuple[str, bool, bool]:
    return _check_market_session(now_utc, tz, label_prefix, open_min, close_min, hours_text)


def get_stock_session_info(
    symbol: str,
    now_utc: Optional[datetime] = None,
    nordnet_hours_only: bool = False,
) -> tuple[str, bool, bool]:
    """
    Palauttaa osakekohtaisen (session_kuvaus, sallitaanko_ostohalytys, onko_ohut_likviditeetti).
    Tukee Pohjoismaita, Eurooppaa, Kanadaa, Aasiaa sekä USA:n kaupankäyntiaikoja.
    Kun nordnet_hours_only=True, sallitaan USA:ssa vain Nordnet Suomen tuetut tunnit
    (pre-market 04:00–09:30 ET + pääsessio 09:30–16:00 ET) ja ohitetaan pyhäpäivät.
    """
    sym = (symbol or "").strip().upper()
    if sym.endswith(".HE"):
        return _check_market_session(now_utc, LOCAL_TZ, "Helsinki", 600, 1110, "10:00–18:30 EET", sym)
    if sym.endswith(".ST"):
        return _check_market_session(now_utc, STOCKHOLM_TZ, "Tukholma", 540, 1050, "09:00–17:30 CET", sym)
    if sym.endswith(".CO"):
        return _check_market_session(now_utc, COPENHAGEN_TZ, "Kööpenhamina", 540, 1020, "09:00–17:00 CET", sym)
    if sym.endswith(".OL"):
        return _check_market_session(now_utc, OSLO_TZ, "Oslo", 540, 980, "09:00–16:20 CET", sym)
    if sym.endswith((".DE", ".PA", ".AS", ".BR", ".SW", ".MI", ".MC")):
        return _check_market_session(now_utc, EUROPE_TZ, "Eurooppa", 540, 1050, "09:00–17:30 CET", sym)
    if sym.endswith(".L"):
        return _check_market_session(now_utc, LONDON_TZ, "Lontoo", 480, 990, "08:00–16:30 UK", sym)
    if sym.endswith(".TO"):
        return _check_market_session(now_utc, TORONTO_TZ, "Toronto", 570, 960, "09:30–16:00 ET", sym)
    if sym.endswith(".T"):
        return _check_market_session(now_utc, TOKYO_TZ, "Tokio", 540, 930, "09:00–15:30 JST", sym)
    if sym.endswith((".KS", ".KQ")):
        return _check_market_session(now_utc, SEOUL_TZ, "Soul", 540, 930, "09:00–15:30 KST", sym)
    if sym.endswith(".HK"):
        return _check_market_session(now_utc, HK_TZ, "Hongkong", 570, 960, "09:30–16:00 HKT", sym)
    if sym.endswith((".TW", ".TWO")):
        return _check_market_session(now_utc, TAIPEI_TZ, "Taipei", 540, 810, "09:00–13:30 TST", sym)
    if sym.endswith(".SI"):
        return _check_market_session(now_utc, SINGAPORE_TZ, "Singapore", 540, 1020, "09:00–17:00 SGT", sym)

    if nordnet_hours_only:
        dt_et = (now_utc or datetime.now(ZoneInfo("UTC"))).astimezone(US_ET_TZ)
        if dt_et.weekday() >= 5:
            return "Viikonloppu (markkina kiinni)", False, True
        if is_market_holiday(sym, dt_et):
            return "USA pyhäpäivä (markkina kiinni)", False, True
        minutes = dt_et.hour * 60 + dt_et.minute
        if 570 <= minutes <= 960:
            return "USA pääsessio (09:30–16:00 ET)", True, False
        if 240 <= minutes < 570:
            return "USA pre-market (Nordnet, ohut likviditeetti)", True, True
        return "Nordnet USA kiinni (jälkikauppa/yö)", False, True

    return get_us_session_info(now_utc)


# --- 3. KRIITTINEN 90/100 OSTOANALYYSI (PUUTTUVIEN LUKUJEN SKAALAUKSELLA) ---
def evaluate_buy_opportunity(m: StockMetrics) -> BuyEvaluation:
    earned = 0.0
    available_max = 0.0
    total_possible_max = 100.0

    reasons: list[str] = []
    red_flags: list[str] = []
    missing: list[str] = []

    # 1. Tuleva P/E (paino 12 p)
    w = 12.0
    if m.pe_forward is not None and m.pe_forward > 0:
        available_max += w
        if m.pe_forward <= 14:
            earned += 12.0
            reasons.append(f"Tuleva P/E {m.pe_forward:.1f}")
        elif m.pe_forward <= 20:
            earned += 6.0
            reasons.append(f"Kohtuullinen tuleva P/E {m.pe_forward:.1f}")
        else:
            red_flags.append(f"Korkea tuleva P/E {m.pe_forward:.1f}")
    else:
        missing.append("Tuleva P/E")

    # 2. Nykyinen P/E vs. historiallinen keskiarvo (paino 12 p)
    w = 12.0
    if (
        m.pe_current is not None
        and m.pe_hist_avg is not None
        and m.pe_current > 0
        and m.pe_hist_avg > 0
    ):
        available_max += w
        ratio = m.pe_current / m.pe_hist_avg
        if ratio <= 0.80:
            earned += 12.0
            reasons.append(f"P/E {m.pe_current:.1f} vs. hist. {m.pe_hist_avg:.1f}")
        elif ratio <= 0.92:
            earned += 6.0
            reasons.append(f"Alle hist. P/E:n ({m.pe_hist_avg:.1f})")
        elif ratio >= 1.25:
            red_flags.append(f"Kallis vs. historia ({m.pe_current:.1f} vs. {m.pe_hist_avg:.1f})")
    else:
        missing.append("Hist. P/E")

    # 3. EV/GP — Enterprise Value / Gross Profit (paino 12 p)
    w = 12.0
    if m.ev_to_gross_profit is not None and m.ev_to_gross_profit > 0:
        available_max += w
        if m.ev_to_gross_profit <= 8.0:
            earned += 12.0
            reasons.append(f"Edullinen EV/GP {m.ev_to_gross_profit:.1f}x")
        elif m.ev_to_gross_profit <= 15.0:
            earned += 6.0
            reasons.append(f"Kohtuullinen EV/GP {m.ev_to_gross_profit:.1f}x")
        else:
            red_flags.append(f"Korkea EV/GP {m.ev_to_gross_profit:.1f}x")
    else:
        missing.append("EV/GP")

    # 4. Pääoman tuotto: ROIC ensisijainen, ROE kevyt fallback (paino 18 p)
    w = 18.0
    if m.roic_pct is not None:
        available_max += w
        if m.roic_pct >= 15.0:
            earned += 18.0
            reasons.append(f"Vahva ROIC {m.roic_pct:.1f} %")
        elif m.roic_pct >= 10.0:
            earned += 10.0
            reasons.append(f"Hyvä ROIC {m.roic_pct:.1f} %")
        else:
            red_flags.append(f"Heikko ROIC {m.roic_pct:.1f} %")
    elif m.roe_pct is not None:
        available_max += w
        if m.roe_pct >= 18.0:
            earned += 18.0
            reasons.append(f"Vahva ROE {m.roe_pct:.1f} % (fallback)")
        elif m.roe_pct >= 12.0:
            earned += 10.0
            reasons.append(f"Hyvä ROE {m.roe_pct:.1f} % (fallback)")
        else:
            red_flags.append(f"Heikko ROE {m.roe_pct:.1f} %")
    else:
        missing.append("ROIC/ROE")

    # 5. Vapaa kassavirta (paino 15 p)
    w = 15.0
    if m.fcf_positive is not None:
        available_max += w
        if m.fcf_positive:
            earned += 15.0
            reasons.append("Positiivinen FCF")
        else:
            red_flags.append("Negatiivinen FCF")
    else:
        missing.append("Vapaa kassavirta")

    # 6. Velkaantuneisuus Net Debt / EBITDA (paino 13 p)
    w = 13.0
    if m.net_debt_to_ebitda is not None:
        available_max += w
        if m.net_debt_to_ebitda <= 1.5:
            earned += 13.0
            reasons.append(f"Net Debt/EBITDA {m.net_debt_to_ebitda:.1f}x")
        elif m.net_debt_to_ebitda <= 3.0:
            earned += 6.0
        else:
            red_flags.append(f"Korkea velka ({m.net_debt_to_ebitda:.1f}x)")
    else:
        missing.append("Velka/EBITDA")

    # 7. SMA200-trendi (paino 9 p)
    w = 9.0
    if m.above_sma200 is not None:
        available_max += w
        if m.above_sma200:
            earned += 9.0
            reasons.append("Yli SMA200")
        else:
            red_flags.append("Alle SMA200")
    else:
        missing.append("SMA200")

    # 8. Etäisyys 52v huipusta (paino 9 p)
    w = 9.0
    if m.pct_below_52w_high is not None:
        available_max += w
        if -30.0 <= m.pct_below_52w_high <= -8.0 and m.above_sma200 is not False:
            earned += 9.0
            reasons.append(f"{abs(m.pct_below_52w_high):.1f} % 52v huipusta")
        elif m.pct_below_52w_high < -45.0:
            red_flags.append(f"Syvä lasku ({m.pct_below_52w_high:.1f} %)")
    else:
        missing.append("52v huippu")

    coverage_pct = round((available_max / total_possible_max) * 100.0, 1)
    score = int(round((earned / available_max) * 100.0)) if available_max > 0 else 0
    score = max(0, min(100, score))

    severe_debt = m.net_debt_to_ebitda is not None and m.net_debt_to_ebitda > 3.5
    negative_fcf = m.fcf_positive is False
    enough_data = coverage_pct >= MIN_COVERAGE_FOR_BUY

    if (
        score >= BUY_SCORE_THRESHOLD
        and enough_data
        and not severe_debt
        and not negative_fcf
        and not red_flags
    ):
        signal = "OSTA"
    elif score >= WATCH_SCORE_THRESHOLD and not severe_debt:
        signal = "ODOTA"
    elif len(red_flags) >= 3 and score < 40:
        signal = "MYY"
    else:
        signal = "VÄHENNÄ"

    return BuyEvaluation(
        signal=signal,
        score=score,
        data_coverage_pct=coverage_pct,
        reasons=reasons[:3],
        red_flags=red_flags[:2],
        missing_fields=missing[:3],
    )


def stock_to_metrics(item: dict, static: Optional[dict] = None) -> StockMetrics:
    """Muuntaa haetun osakedatan StockMetrics-olioksi evaluate_buy_opportunity-funktiolle."""
    raw_price = _safe_float(item.get("price"))
    raw_chg = _safe_float(item.get("change_pct"))
    name = (static or {}).get("name") or item.get("name") or item.get("symbol", "")

    return StockMetrics(
        ticker=item.get("symbol", ""),
        name=name,
        price=raw_price if raw_price is not None else 0.0,
        change_pct=raw_chg if raw_chg is not None else 0.0,
        pe_current=_safe_float(item.get("trailing_pe")),
        pe_forward=_safe_float(item.get("forward_pe")),
        pe_hist_avg=_safe_float(item.get("pe_hist_avg")),
        roe_pct=_safe_float(item.get("roe_pct")),
        net_debt_to_ebitda=_safe_float(item.get("net_debt_to_ebitda")),
        fcf_positive=item.get("fcf_positive"),
        pct_below_52w_high=_safe_float(item.get("pct_below_52w_high")),
        above_sma200=item.get("above_sma200"),
        roic_pct=_safe_float(item.get("roic_pct")),
        ev_to_gross_profit=_safe_float(item.get("ev_to_gross_profit")),
        currency=item.get("currency"),
        market_cap=_safe_float(item.get("market_cap")),
        target_price=_safe_float(item.get("target_price")),
        recommendation=item.get("recommendation"),
        dividend_yield=_safe_float(item.get("dividend_yield")),
        sector=item.get("sector"),
        fifty_two_high=_safe_float(item.get("fifty_two_high")),
        fifty_two_low=_safe_float(item.get("fifty_two_low")),
        sma200=_safe_float(item.get("sma200")),
        industry=item.get("industry"),
        next_earnings_date=item.get("next_earnings_date"),
        revenue_growth_pct=_safe_float(item.get("revenue_growth_pct")),
        earnings_growth_pct=_safe_float(item.get("earnings_growth_pct")),
    )


def compute_signal(item: dict, static: Optional[dict] = None):
    """Yhteensopivuuskääre, joka palauttaa yhtenäisen signaalin evaluate_buy_opportunityn pohjalta."""
    ev = evaluate_buy_opportunity(stock_to_metrics(item, static))
    badge, color = format_signal_badge(ev.signal)
    return badge, color, ev.score, ev.reasons


def screen_opportunities(opportunity_stocks=None, exclude_symbols=None):
    """
    Screenaa OPPORTUNITY_STOCKS-listalta osakkeet, jotka saavat OSTA-signaalin
    (score >= 90, datakattavuus >= 75 %, ei punaisia lippuja).
    """
    if opportunity_stocks is None:
        opportunity_stocks = OPPORTUNITY_STOCKS
    excluded = {s.upper() for s in (exclude_symbols or set())}

    print("Screenataan ostomahdollisuuksia mahdollisuusuniversumista...")
    hits = []
    for stock in opportunity_stocks:
        if stock["symbol"].upper() in excluded:
            continue
        try:
            data = fetch_stock_data(stock["symbol"])
            ev = evaluate_buy_opportunity(stock_to_metrics(data, stock))
            if ev.signal == "OSTA":
                hits.append((data, stock, ev))
        except Exception:
            pass

    hits.sort(key=lambda x: (x[2].score, x[2].data_coverage_pct), reverse=True)
    return hits


def format_target_price(target, current_price, currency="EUR"):
    if target is None or current_price is None or current_price <= 0:
        return "N/A"
    curr_symbol = "€" if currency in ["EUR", "eur"] else ("$" if currency in ["USD", "usd"] else currency)
    upside = ((target - current_price) / current_price) * 100
    color = "green" if upside >= 0 else "red"
    return f"{target:.2f} {curr_symbol} ([{color}]{upside:+.1f}%[/{color}])"

def _resolve_live_price_and_change(info: dict, ticker) -> tuple[Optional[float], Optional[float], Optional[float], Optional[float]]:
    """
    Palauttaa (price, prev_close, change, change_pct) huomioiden myös
    laajennetut 23/5-kaupankäyntitunnit (PRE / POST / POSTPOST) kun saatavilla.
    """
    market_state = str(info.get("marketState") or "").upper()
    reg_price = _safe_float(info.get("currentPrice") or info.get("regularMarketPrice"))
    prev_close = _safe_float(info.get("regularMarketPreviousClose") or info.get("previousClose"))

    ext_price = None
    ext_chg = None
    ext_chg_pct = None
    if market_state == "PRE":
        ext_price = _safe_float(info.get("preMarketPrice"))
        ext_chg = _safe_float(info.get("preMarketChange"))
        ext_chg_pct = _safe_float(info.get("preMarketChangePercent"))
    elif market_state in {"POST", "POSTPOST"}:
        ext_price = _safe_float(info.get("postMarketPrice"))
        ext_chg = _safe_float(info.get("postMarketChange"))
        ext_chg_pct = _safe_float(info.get("postMarketChangePercent"))

    if ext_price is not None and ext_price > 0:
        ref_close = reg_price if (reg_price is not None and reg_price > 0) else prev_close
        change = ext_chg if ext_chg is not None else ((ext_price - ref_close) if ref_close else None)
        change_pct = (
            ext_chg_pct
            if ext_chg_pct is not None
            else (((ext_price - ref_close) / ref_close) * 100.0 if (ref_close and ref_close > 0) else None)
        )
        return ext_price, ref_close, change, change_pct

    price_num = reg_price
    prev_num = prev_close
    if price_num is None:
        try:
            hist = ticker.history(period="2d")
            if not hist.empty:
                price_num = _safe_float(hist["Close"].iloc[-1])
                if len(hist) > 1:
                    prev_num = _safe_float(hist["Close"].iloc[-2])
        except Exception:
            pass

    change = None
    change_pct = None
    if price_num is not None and prev_num is not None and prev_num > 0:
        change = price_num - prev_num
        change_pct = (change / prev_num) * 100.0
    return price_num, prev_num, change, change_pct


def _extract_next_earnings_date(info: dict, ticker=None) -> Optional[str]:
    """Poimii seuraavan tulosjulkistuspäivän ISO-muodossa (YYYY-MM-DD), jos saatavilla."""
    for key in ("earningsTimestampStart", "earningsTimestamp"):
        ts = _safe_float(info.get(key))
        if ts is not None and ts > 0:
            try:
                return datetime.fromtimestamp(ts, tz=LOCAL_TZ).strftime("%Y-%m-%d")
            except (OSError, OverflowError, ValueError):
                pass
    if ticker is not None:
        try:
            cal = ticker.calendar
            if isinstance(cal, dict):
                ed = cal.get("Earnings Date")
                if isinstance(ed, (list, tuple)) and ed:
                    first = ed[0]
                    if hasattr(first, "strftime"):
                        return first.strftime("%Y-%m-%d")
                    return str(first)[:10]
        except Exception:
            pass
    return None


def _compute_fundamentals_from_info(info: dict, ticker, fetch_statements: bool = True) -> dict:
    """Laskee perustunnusluvut yfinance info-sanakirjasta sekä valinnaisista tilinpäätöstauluista."""
    currency = info.get("currency", "EUR")
    trading_currency = str(info.get("currency") or "").upper()
    financial_currency = str(info.get("financialCurrency") or "").upper()
    same_currency = not trading_currency or not financial_currency or trading_currency == financial_currency

    reg_price = _safe_float(info.get("currentPrice") or info.get("regularMarketPrice"))
    trailing_pe = _safe_float(info.get("trailingPE"))
    forward_pe = _safe_float(info.get("forwardPE"))
    market_cap = _safe_float(info.get("marketCap"))
    shares_outstanding = _safe_float(info.get("sharesOutstanding"))
    if (shares_outstanding is None or shares_outstanding <= 0) and market_cap and reg_price and reg_price > 0:
        shares_outstanding = market_cap / reg_price

    trailing_eps = _safe_float(info.get("trailingEps"))
    if trailing_eps is None and reg_price and trailing_pe and trailing_pe > 0:
        trailing_eps = reg_price / trailing_pe
    forward_eps = _safe_float(info.get("forwardEps"))
    if forward_eps is None and reg_price and forward_pe and forward_pe > 0:
        forward_eps = reg_price / forward_pe

    roe_raw = _safe_float(info.get("returnOnEquity"))
    roe_pct = round(roe_raw * 100.0, 2) if roe_raw is not None else None

    total_debt = _safe_float(info.get("totalDebt"))
    total_cash = _safe_float(info.get("totalCash"))
    ebitda = _safe_float(info.get("ebitda"))
    net_debt_to_ebitda = None
    if total_debt is not None and total_cash is not None and ebitda is not None and ebitda > 0:
        net_debt_to_ebitda = round((total_debt - total_cash) / ebitda, 2)

    inc = None
    bs = None
    roic_pct = None
    bs_debt = None
    bs_cash = None
    if fetch_statements and ticker is not None:
        try:
            inc = ticker.income_stmt
        except Exception:
            inc = None
        try:
            bs = ticker.balance_sheet
        except Exception:
            bs = None

        ebit = _latest_statement_value(inc, ("EBIT", "Operating Income"))
        tax_rate = _latest_statement_value(inc, ("Tax Rate For Calcs",))
        if tax_rate is None:
            tax_prov = _latest_statement_value(inc, ("Tax Provision",))
            pretax = _latest_statement_value(inc, ("Pretax Income",))
            if tax_prov is not None and pretax is not None and pretax > 0:
                tax_rate = tax_prov / pretax

        bs_equity = _latest_statement_value(
            bs, ("Stockholders Equity", "Common Stock Equity", "Total Equity Gross Minority Interest")
        )
        bs_debt = _latest_statement_value(
            bs, ("Total Debt", "Long Term Debt And Capital Lease Obligation", "Long Term Debt")
        )
        bs_cash = _latest_statement_value(
            bs, ("Cash Cash Equivalents And Short Term Investments", "Cash And Cash Equivalents")
        )
        roic_pct = compute_roic_pct(ebit, tax_rate, bs_equity, bs_debt, bs_cash)

    gross_profit = _safe_float(info.get("grossProfits"))
    if gross_profit is None and inc is not None:
        gross_profit = _latest_statement_value(inc, ("Gross Profit",))
    ev_debt = total_debt if total_debt is not None else bs_debt
    ev_cash = total_cash if total_cash is not None else bs_cash
    ev_to_gross_profit = (
        compute_ev_to_gross_profit(market_cap, ev_debt, ev_cash, gross_profit)
        if same_currency
        else None
    )

    fcf = _safe_float(info.get("freeCashflow"))
    fcf_positive = (fcf > 0) if fcf is not None else None

    return {
        "currency": currency,
        "financial_currency": financial_currency or None,
        "trailing_pe": trailing_pe,
        "forward_pe": forward_pe,
        "pe_hist_avg": _safe_float(info.get("pe_hist_avg")),
        "trailing_eps": trailing_eps,
        "forward_eps": forward_eps,
        "roe_pct": roe_pct,
        "roic_pct": roic_pct,
        "total_debt": ev_debt,
        "total_cash": ev_cash,
        "ebitda": ebitda,
        "gross_profit": gross_profit,
        "ev_to_gross_profit": ev_to_gross_profit,
        "net_debt_to_ebitda": net_debt_to_ebitda,
        "fcf_positive": fcf_positive,
        "market_cap": market_cap,
        "shares_outstanding": shares_outstanding,
        "fifty_two_high": _safe_float(info.get("fiftyTwoWeekHigh")),
        "fifty_two_low": _safe_float(info.get("fiftyTwoWeekLow")),
        "sma200": _safe_float(info.get("twoHundredDayAverage")),
        "dividend_yield": info.get("dividendYield"),
        "target_price": _safe_float(info.get("targetMeanPrice")),
        "recommendation": info.get("recommendationKey"),
        "sector": info.get("sector"),
        "industry": info.get("industry"),
        "next_earnings_date": _extract_next_earnings_date(info, ticker if fetch_statements else None),
        "revenue_growth_pct": (
            round(_safe_float(info.get("revenueGrowth")) * 100.0, 1)
            if _safe_float(info.get("revenueGrowth")) is not None
            else None
        ),
        "earnings_growth_pct": (
            round(_safe_float(info.get("earningsGrowth")) * 100.0, 1)
            if _safe_float(info.get("earningsGrowth")) is not None
            else None
        ),
    }


def fetch_stock_data(symbol):
    import yfinance as yf
    ticker = yf.Ticker(symbol)

    info = {}
    try:
        info = ticker.info or {}
    except Exception:
        info = {}

    price_num, prev_num, change, change_pct = _resolve_live_price_and_change(info, ticker)
    fund = _compute_fundamentals_from_info(info, ticker, fetch_statements=True)

    high52 = fund["fifty_two_high"]
    pct_below_52w_high = None
    if price_num is not None and price_num > 0 and high52 is not None and high52 > 0:
        pct_below_52w_high = round(((price_num - high52) / high52) * 100.0, 2)
    else:
        hi_chg = _safe_float(info.get("fiftyTwoWeekHighChangePercent"))
        if hi_chg is not None:
            pct_below_52w_high = round(hi_chg * 100.0, 2)

    sma200 = fund["sma200"]
    above_sma200 = None
    if price_num is not None and price_num > 0 and sma200 is not None and sma200 > 0:
        above_sma200 = price_num > sma200
    else:
        sma_chg = _safe_float(info.get("twoHundredDayAverageChangePercent"))
        if sma_chg is not None:
            above_sma200 = sma_chg > 0

    return {
        "symbol": symbol,
        "name": info.get("shortName") or info.get("longName") or symbol,
        "currency": fund["currency"],
        "price": price_num,
        "prev_close": prev_num,
        "change": change,
        "change_pct": change_pct,
        "trailing_pe": fund["trailing_pe"],
        "forward_pe": fund["forward_pe"],
        "pe_hist_avg": fund["pe_hist_avg"],
        "roe_pct": fund["roe_pct"],
        "roic_pct": fund["roic_pct"],
        "ev_to_gross_profit": fund["ev_to_gross_profit"],
        "net_debt_to_ebitda": fund["net_debt_to_ebitda"],
        "fcf_positive": fund["fcf_positive"],
        "pct_below_52w_high": pct_below_52w_high,
        "above_sma200": above_sma200,
        "sma200": sma200,
        "market_cap": fund["market_cap"],
        "dividend_yield": fund["dividend_yield"],
        "fifty_two_low": fund["fifty_two_low"],
        "fifty_two_high": high52,
        "target_price": fund["target_price"],
        "recommendation": fund["recommendation"],
        "sector": fund["sector"],
        "industry": fund["industry"],
        "next_earnings_date": fund["next_earnings_date"],
        "revenue_growth_pct": fund["revenue_growth_pct"],
        "earnings_growth_pct": fund["earnings_growth_pct"],
    }

def print_rich_table(stock_items):
    from rich.console import Console
    from rich.table import Table
    from rich.panel import Panel
    from rich.text import Text

    console = Console()

    # Otsikkopaneeli
    now_str = datetime.now().strftime("%d.%m.%Y klo %H:%M")
    header_text = Text()
    header_text.append("📊 HUGO PINTA — MARKKINADATA & VALUAATIO-TERMINAALI\n", style="bold cyan")
    header_text.append(f"Päivitetty: {now_str} • Seurannassa: {len(stock_items)} keskeistä osaketta", style="dim")
    console.print(Panel(header_text, border_style="cyan"))

    # Taulukko
    table = Table(title="Osakekurssit, suositukset ja keskeiset kertoimet", border_style="bright_black", header_style="bold bright_white")

    table.add_column("Symboli", style="bold white", no_wrap=True)
    table.add_column("Yhtiö", style="cyan")
    table.add_column("Markkina", style="dim")
    table.add_column("Hinta", justify="right", style="bold white")
    table.add_column("Päivän muutos", justify="right")
    table.add_column("Signaali", justify="center")
    table.add_column("Pisteet", justify="right")
    table.add_column("Data %", justify="right")
    table.add_column("Suositus", justify="center")
    table.add_column("Tavoitehinta", justify="right")
    table.add_column("P/E (TTM)", justify="right")
    table.add_column("Fwd P/E", justify="right")
    table.add_column("Markkina-arvo", justify="right")
    table.add_column("Osinko %", justify="right")
    table.add_column("52 vk vaihtelu", justify="center", style="dim")

    for item, static in stock_items:
        sym = static.get("symbol", item["symbol"])
        name = static.get("name", item["name"])
        ex = static.get("exchange", "")
        curr = item.get("currency", "EUR")

        price_str = format_currency(item.get("price"), curr)

        # Muutosväritys
        chg_pct = item.get("change_pct")
        chg_val = item.get("change")
        if chg_pct is not None and chg_val is not None:
            sign = "+" if chg_pct >= 0 else ""
            color = "green" if chg_pct >= 0 else "red"
            chg_str = f"[{color}]{sign}{chg_pct:.2f}% ({sign}{chg_val:.2f})[/{color}]"
        else:
            chg_str = "N/A"

        # Sijoitussignaali & kattavuus
        ev = evaluate_buy_opportunity(stock_to_metrics(item, static))
        badge, signal_color = format_signal_badge(ev.signal)
        signal_str = f"[{signal_color}]{badge}[/{signal_color}]"
        score_str = f"[{signal_color}]{ev.score}/100[/{signal_color}]"
        cov_color = "green" if ev.data_coverage_pct >= MIN_COVERAGE_FOR_BUY else "yellow"
        cov_str = f"[{cov_color}]{_format_coverage_pct(ev.data_coverage_pct)}[/{cov_color}]"

        # Suositus (Osta/Myy/Lisää/Vähennä/Pidä)
        rec_text, rec_color = map_recommendation(item.get("recommendation"))
        rec_str = f"[{rec_color}]{rec_text}[/{rec_color}]"

        # Tavoitehinta ja nousuvara
        target_str = format_target_price(item.get("target_price"), item.get("price"), curr)

        pe_str = format_pe(item.get("trailing_pe"))
        fwd_pe_str = format_pe(item.get("forward_pe"))
        mcap_str = format_market_cap(item.get("market_cap"), curr)
        div_str = format_dividend(item.get("dividend_yield"))

        low52 = item.get("fifty_two_low")
        high52 = item.get("fifty_two_high")
        if low52 and high52:
            range52 = f"{low52:.1f} - {high52:.1f}"
        else:
            range52 = "N/A"

        table.add_row(
            sym, name, ex, price_str, chg_str, signal_str, score_str, cov_str,
            rec_str, target_str, pe_str, fwd_pe_str, mcap_str, div_str, range52,
        )

    console.print(table)
    console.print()


def print_signals_view(stock_items):
    """Tulostaa yksityiskohtaisen sijoitussignaalianalyysin kaikille osakkeille."""
    from rich.console import Console
    from rich.panel import Panel

    console = Console()
    now_str = datetime.now().strftime("%d.%m.%Y klo %H:%M")

    console.print()
    console.print(Panel(
        f"[bold yellow]💡 SIJOITUSSIGNAALIANALYYSI[/bold yellow]\n"
        f"[dim]Päivitetty: {now_str} — Suhteellinen pisteytys (0–100) & datakattavuus[/dim]",
        border_style="yellow"
    ))

    # Järjestetään pisteiden ja datakattavuuden mukaan (paras ensin)
    scored = []
    for item, static in stock_items:
        ev = evaluate_buy_opportunity(stock_to_metrics(item, static))
        scored.append((ev, item, static))
    scored.sort(key=lambda x: (x[0].score, x[0].data_coverage_pct), reverse=True)

    for ev, item, static in scored:
        sym = static.get("symbol", item["symbol"])
        name = static.get("name", item["name"])
        curr = item.get("currency", "EUR")
        price_str = format_currency(item.get("price"), curr)
        badge, signal_color = format_signal_badge(ev.signal)

        detail_lines = []
        for r in ev.reasons:
            detail_lines.append(f"  ✅ {r}")
        for rf in ev.red_flags:
            detail_lines.append(f"  ⚠️  {rf}")
        if ev.missing_fields:
            detail_lines.append(f"  ℹ️  Puuttuu: {', '.join(ev.missing_fields)}")
        if not detail_lines:
            detail_lines.append("  ℹ️  Ei riittävästi dataa analyysiin")

        body_text = (
            f"[bold white]{name} ({sym})[/bold white]  •  "
            f"Hinta: [bold]{price_str}[/bold]  •  "
            f"Pisteet: [bold]{ev.score}/100[/bold]  •  "
            f"Datakattavuus: [bold]{_format_coverage_pct(ev.data_coverage_pct)}[/bold]\n\n"
            + "\n".join(detail_lines)
        )
        border = "green" if ev.signal == "OSTA" else ("yellow" if ev.signal == "ODOTA" else "red")
        console.print(Panel(body_text, title=f"[{signal_color}]{badge}[/{signal_color}]", border_style=border))

    console.print("[dim]Huom: Signaali on kvantitatiivinen indikaattori, ei sijoitusneuvonta. Tee aina oma analyysi.[/dim]\n")


def print_detail_view(symbol):
    from rich.console import Console
    from rich.panel import Panel

    console = Console()
    console.print(f"[bold cyan]Haetaan syväanalyysia osakkeelle: {symbol}...[/bold cyan]")
    data = fetch_stock_data(symbol)
    ev = evaluate_buy_opportunity(stock_to_metrics(data))
    badge, signal_color = format_signal_badge(ev.signal)

    curr = data.get("currency", "EUR")
    chg_pct = data.get("change_pct")
    if chg_pct is not None:
        color = "green" if chg_pct >= 0 else "red"
        sign = "+" if chg_pct >= 0 else ""
        chg_display = f"[{color}]{sign}{chg_pct:.2f}%[/{color}]"
    else:
        chg_display = "N/A"

    rec_text, rec_color = map_recommendation(data.get("recommendation"))
    target_str = format_target_price(data.get("target_price"), data.get("price"), curr)

    roe_str = f"{data['roe_pct']:.1f} %" if data.get("roe_pct") is not None else "N/A"
    roic_str = f"{data['roic_pct']:.1f} %" if data.get("roic_pct") is not None else "N/A"
    evgp_str = f"{data['ev_to_gross_profit']:.1f}x" if data.get("ev_to_gross_profit") is not None else "N/A"
    nd_str = f"{data['net_debt_to_ebitda']:.1f}x" if data.get("net_debt_to_ebitda") is not None else "N/A"
    fcf_str = "Positiivinen" if data.get("fcf_positive") is True else ("Negatiivinen" if data.get("fcf_positive") is False else "N/A")
    sma_str = "Yli SMA200" if data.get("above_sma200") is True else ("Alle SMA200" if data.get("above_sma200") is False else "N/A")
    hi_str = f"{data['pct_below_52w_high']:+.1f} %" if data.get("pct_below_52w_high") is not None else "N/A"

    panel_content = f"""
[bold white]{data['name']} ({symbol})[/bold white]
Hinta: [bold]{format_currency(data['price'], curr)}[/bold]  Muutos: {chg_display}
Markkina-arvo: {format_market_cap(data['market_cap'], curr)}

[bold cyan]Osto- ja laatusignaali:[/bold cyan]
• Signaali: [{signal_color}]{badge}[/{signal_color}] ({ev.score}/100, datakattavuus {_format_coverage_pct(ev.data_coverage_pct)})
• Vahvuudet: {', '.join(ev.reasons) if ev.reasons else '—'}
• Punaiset liput: {', '.join(ev.red_flags) if ev.red_flags else 'Ei punaisia lippuja'}
• Puuttuvat mittarit: {', '.join(ev.missing_fields) if ev.missing_fields else 'Ei puutteita'}

[bold cyan]Konsensus-suositus & Tavoitehinta:[/bold cyan]
• Suositus: [{rec_color}]{rec_text}[/{rec_color}]
• Analyytikkojen tavoitehinta: {target_str}

[bold cyan]Arvostus- ja laatumittarit:[/bold cyan]
• P/E (toteutunut TTM): {format_pe(data['trailing_pe'])}  |  Forward P/E: {format_pe(data['forward_pe'])}  |  EV/GP: {evgp_str}
• ROIC: {roic_str}  |  ROE: {roe_str}  |  Net Debt / EBITDA: {nd_str}  |  FCF: {fcf_str}
• SMA200-trendi: {sma_str}  |  Etäisyys 52v huipusta: {hi_str}
• Osinkotuotto: {format_dividend(data['dividend_yield'])}
• 52 viikon vaihteluväli: {format_currency(data['fifty_two_low'], curr)} - {format_currency(data['fifty_two_high'], curr)}
"""
    console.print(Panel(panel_content.strip(), title=f"Yhtiöanalyysi: {symbol}", border_style="cyan"))


def export_markdown_report(stock_items, filename="markkinakatsaus.md"):
    now_str = datetime.now().strftime("%d.%m.%Y klo %H:%M")
    with open(filename, "w", encoding="utf-8") as f:
        f.write(f"# Hugo Pinta — Markkinakatsaus\n\n")
        f.write(f"*Päivitetty: {now_str}*\n\n")
        f.write("| Symboli | Yhtiö | Markkina | Hinta | Päivän muutos | Signaali | Pisteet | Data % | Suositus | Tavoitehinta (Upside) | P/E (TTM) | Fwd P/E | Markkina-arvo | Osinko % |\n")
        f.write("| :--- | :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |\n")
        for item, static in stock_items:
            sym = static.get("symbol", item["symbol"])
            name = static.get("name", item["name"])
            ex = static.get("exchange", "")
            curr = item.get("currency", "EUR")
            price_str = format_currency(item.get("price"), curr)
            chg = item.get("change_pct")
            chg_str = f"{chg:+.2f} %" if chg is not None else "N/A"
            ev = evaluate_buy_opportunity(stock_to_metrics(item, static))
            badge, _ = format_signal_badge(ev.signal)
            rec_text, _ = map_recommendation(item.get("recommendation"))
            target_str = format_target_price(item.get("target_price"), item.get("price"), curr)
            clean_target = target_str.replace("[green]", "").replace("[/green]", "").replace("[red]", "").replace("[/red]", "")
            pe_str = format_pe(item.get("trailing_pe"))
            fwd_pe_str = format_pe(item.get("forward_pe"))
            mcap_str = format_market_cap(item.get("market_cap"), curr)
            div_str = format_dividend(item.get("dividend_yield"))
            f.write(
                f"| **{sym}** | {name} | {ex} | {price_str} | {chg_str} | {badge} | {ev.score}/100 | "
                f"{_format_coverage_pct(ev.data_coverage_pct)} | **{rec_text}** | {clean_target} | "
                f"{pe_str} | {fwd_pe_str} | {mcap_str} | {div_str} |\n"
            )
        f.write(f"\n*Raportti generoitu automaattisesti Pythonilla (`uv run tracker.py`).*\n")
    print(f"✅ Markkinakatsaus tallennettu tiedostoon: {filename}")


def _fetch_google_news_rss_items(symbol: str, max_items: int = 3) -> list[dict]:
    """Varauutislähde (Google News RSS, stdlib XML-jäsennys) jos Yahoo Financen uutisrajapinta ei vastaa."""
    sym = (symbol or "").strip().upper()
    if not sym:
        return []
    is_fi = sym.endswith(".HE")
    query = sym[:-3] if is_fi else f"{sym} stock"
    locale = "hl=fi&gl=FI&ceid=FI:fi" if is_fi else "hl=en-US&gl=US&ceid=US:en"
    rss_url = f"https://news.google.com/rss/search?q={quote_plus(query)}&{locale}"
    try:
        resp = requests.get(rss_url, timeout=8)
        if resp.status_code != 200 or not resp.text:
            return []
        root = ET.fromstring(resp.text)
        items: list[dict] = []
        for elem in root.findall("./channel/item"):
            if len(items) >= max_items:
                break
            title = (elem.findtext("title") or "").strip()
            if not title:
                continue
            link = (elem.findtext("link") or "").strip()
            pub_raw = (elem.findtext("pubDate") or "").strip()
            pub_txt = ""
            if pub_raw:
                try:
                    pub_txt = parsedate_to_datetime(pub_raw).astimezone(LOCAL_TZ).strftime("%d.%m.%Y")
                except (TypeError, ValueError, OverflowError):
                    pub_txt = ""
            items.append({"title": title, "url": link, "published": pub_txt})
        return items
    except Exception:
        return []


def fetch_stock_news_items(symbol: str, max_items: int = 3) -> list[dict]:
    """Hakee tuoreimmat uutisartikkelit (yfinance ensisijainen, Google News RSS varalähteenä)."""
    items: list[dict] = []
    try:
        import yfinance as yf
        ticker = yf.Ticker(symbol)
        news = ticker.news or []
        for article in news:
            if len(items) >= max_items:
                break
            content = article.get("content") if isinstance(article.get("content"), dict) else {}
            title = (content.get("title") or article.get("title") or "").strip()
            if not title:
                continue
            url = (
                (content.get("canonicalUrl") or {}).get("url")
                or (content.get("clickThroughUrl") or {}).get("url")
                or article.get("link")
                or ""
            )
            pub_raw = content.get("pubDate") or article.get("providerPublishTime")
            pub_txt = ""
            if isinstance(pub_raw, (int, float)) and pub_raw > 0:
                try:
                    pub_txt = datetime.fromtimestamp(pub_raw, tz=LOCAL_TZ).strftime("%d.%m.%Y")
                except (OSError, OverflowError, ValueError):
                    pub_txt = ""
            elif isinstance(pub_raw, str) and len(pub_raw) >= 10:
                try:
                    pub_txt = date.fromisoformat(pub_raw[:10]).strftime("%d.%m.%Y")
                except ValueError:
                    pub_txt = ""
            items.append({"title": title, "url": str(url).strip(), "published": pub_txt})
    except Exception:
        items = []

    if items:
        return items
    return _fetch_google_news_rss_items(symbol, max_items=max_items)


def fetch_stock_news(symbol, max_items=2):
    """Hakee viimeisimmät uutisotsikot yfinancesta tietylle osakkeelle."""
    return [item["title"] for item in fetch_stock_news_items(symbol, max_items=max_items)]


def _target_upside_pct(m: StockMetrics) -> Optional[float]:
    if m.target_price is not None and m.price is not None and m.price > 0 and m.target_price > 0:
        return ((m.target_price - m.price) / m.price) * 100.0
    return None


def build_timely_buy_thesis(m: StockMetrics, ev: BuyEvaluation) -> str:
    """Rakentaa tiiviin, tarkkoihin ajankohtaisiin tunnuslukuihin perustuvan ostoargumentin."""
    parts: list[str] = []
    if m.pe_forward is not None and m.pe_forward > 0:
        parts.append(f"Fwd P/E {m.pe_forward:.1f}")
    if m.ev_to_gross_profit is not None and m.ev_to_gross_profit > 0:
        parts.append(f"EV/GP {m.ev_to_gross_profit:.1f}x")
    if m.roic_pct is not None:
        parts.append(f"ROIC {m.roic_pct:.0f} %")
    elif m.roe_pct is not None:
        parts.append(f"ROE {m.roe_pct:.0f} %")
    if m.revenue_growth_pct is not None:
        parts.append(f"LV {m.revenue_growth_pct:+.0f} %")
    if m.net_debt_to_ebitda is not None:
        parts.append(f"Velka {m.net_debt_to_ebitda:.1f}x")
    upside = _target_upside_pct(m)
    if upside is not None:
        rec_short, _ = map_recommendation(m.recommendation)
        if rec_short != "N/A":
            parts.append(f"{rec_short} ({upside:+.0f} %)")
        else:
            parts.append(f"Tav. {upside:+.0f} %")
    elif m.pct_below_52w_high is not None and m.pct_below_52w_high < 0:
        parts.append(f"{m.pct_below_52w_high:.0f} % huipusta")
    if parts:
        return " | ".join(parts[:6])
    return " | ".join(ev.reasons) if ev.reasons else "Vahvat perustekijät"


def build_timely_catalyst_line(
    m: StockMetrics,
    news_items: Optional[list[dict]],
    stock_session_label: str,
    stock_thin: bool,
    now_local: Optional[datetime] = None,
) -> str:
    """Tiivistää tuoreimman uutisen, tulosjulkistuspäivän ja sessiotilan yhdelle riville."""
    _, now_dt = _local_today_and_now(now_local)
    segs: list[str] = []
    if news_items:
        top = news_items[0]
        title = str(top.get("title", "")).strip()
        if title:
            short_title = (title[:72] + "…") if len(title) > 73 else title
            pub = top.get("published")
            segs.append(f"Uutinen ({pub}): {short_title}" if pub else f"Uutinen: {short_title}")
    if m.next_earnings_date:
        try:
            ed = date.fromisoformat(str(m.next_earnings_date)[:10])
            days = (ed - now_dt.date()).days
            if days >= 0:
                segs.append(f"Tulos {ed.strftime('%d.%m.')} ({days} pv)")
        except ValueError:
            pass
    if stock_thin:
        segs.append("ohut likviditeetti")
    elif not segs:
        segs.append(stock_session_label)
    return " | ".join(segs)


def _format_coverage_pct(pct: float) -> str:
    """Muotoilee datakattavuuden siistiksi prosenttitekstiksi."""
    return f"{pct:.0f}%" if pct == int(pct) else f"{pct:.1f}%"


def _format_ntfy_stock_line(item: dict, static: dict, ev: BuyEvaluation) -> str:
    """Muotoilee yhden oman osakkeen rivin ntfy-ilmoitukseen ilman toistoa."""
    name = static.get("name", item.get("name", item["symbol"])).split(" ")[0]
    curr = item.get("currency", "EUR")
    price_str = format_currency(item.get("price"), curr)
    chg = item.get("change_pct")
    chg_str = f"{chg:+.1f}%" if chg is not None else "N/A"
    badge, _ = format_signal_badge(ev.signal)
    cov_str = _format_coverage_pct(ev.data_coverage_pct)
    return f"• {name}: {price_str} ({chg_str}) — {badge} ({ev.score}/100, data {cov_str})"


def _format_ntfy_opportunities(opportunities) -> list[str]:
    """Muotoilee uudet ostomahdollisuudet syineen ja datakattavuuksineen."""
    if not opportunities:
        return []
    lines = ["", "✨ Uudet mahdollisuudet:"]
    for data, stock, ev in opportunities:
        name = stock.get("name", data.get("name", data["symbol"])).split(" ")[0]
        curr = data.get("currency", "EUR")
        price_str = format_currency(data.get("price"), curr)
        chg = data.get("change_pct")
        chg_str = f" ({chg:+.1f}%)" if chg is not None else ""
        badge, _ = format_signal_badge(ev.signal)
        cov_str = _format_coverage_pct(ev.data_coverage_pct)
        reason_str = ", ".join(ev.reasons) if ev.reasons else "Vahva kvantitatiivinen arvostussignaali"
        lines.append(f"• {name}: {price_str}{chg_str} [{badge} {ev.score}/100, data {cov_str}] — {reason_str}")
    return lines


# --- 4. HÄLYTYSHISTORIA (ESTÄÄ SAMAN PÄIVÄN TOISTOT) ---
def load_alert_history(path: Optional[Path] = None) -> dict[str, dict]:
    target = path if path is not None else HISTORY_FILE
    if not target.exists():
        return {}
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, OSError):
        return {}


def save_alert_history(history: dict[str, dict], path: Optional[Path] = None) -> None:
    target = path if path is not None else HISTORY_FILE
    target.write_text(json.dumps(history, indent=2, ensure_ascii=False), encoding="utf-8")


def _local_today_and_now(now_local: Optional[datetime] = None) -> tuple[str, datetime]:
    now_dt = (now_local or datetime.now(LOCAL_TZ)).astimezone(LOCAL_TZ)
    return now_dt.strftime("%Y-%m-%d"), now_dt


def _has_sent_today(
    key: str,
    history: dict[str, dict],
    now_local: Optional[datetime] = None,
) -> bool:
    today_str, _ = _local_today_and_now(now_local)
    prev = history.get(key)
    return bool(prev and prev.get("date") == today_str)


def can_send_buy_alert_today(
    ticker: str,
    score: int,
    history: dict[str, dict],
    now_local: Optional[datetime] = None,
) -> bool:
    if score < BUY_SCORE_THRESHOLD:
        return False
    return not _has_sent_today(ticker.strip().upper(), history, now_local)


def record_buy_alert_sent(
    ticker: str,
    score: int,
    history: dict[str, dict],
    now_local: Optional[datetime] = None,
    report_url: Optional[str] = None,
) -> None:
    today_str, now_dt = _local_today_and_now(now_local)
    entry: dict = {
        "date": today_str,
        "score": int(score),
        "sent_at": now_dt.isoformat(),
    }
    if report_url:
        entry["report_url"] = report_url
    history[ticker.strip().upper()] = entry


def can_send_evening_digest_today(
    history: dict[str, dict],
    now_local: Optional[datetime] = None,
) -> bool:
    return not _has_sent_today(EVENING_DIGEST_HISTORY_KEY, history, now_local)


def record_evening_digest_sent(
    history: dict[str, dict],
    now_local: Optional[datetime] = None,
) -> None:
    today_str, now_dt = _local_today_and_now(now_local)
    history[EVENING_DIGEST_HISTORY_KEY] = {
        "date": today_str,
        "sent_at": now_dt.isoformat(),
    }


def can_send_exit_warning_today(
    ticker: str,
    history: dict[str, dict],
    now_local: Optional[datetime] = None,
) -> bool:
    return not _has_sent_today(exit_warning_history_key(ticker), history, now_local)


def record_exit_warning_sent(
    ticker: str,
    reasons: list[str],
    history: dict[str, dict],
    now_local: Optional[datetime] = None,
    report_url: Optional[str] = None,
) -> None:
    today_str, now_dt = _local_today_and_now(now_local)
    entry: dict = {
        "date": today_str,
        "reasons": list(reasons[:3]),
        "sent_at": now_dt.isoformat(),
    }
    if report_url:
        entry["report_url"] = report_url
    history[exit_warning_history_key(ticker)] = entry


# --- 4B. 90+ OSTORAPORTIT (MARKDOWN + GIT-JULKAISU) ---
def sanitize_report_ticker(ticker: str) -> str:
    """Normalisoi osaketickerin turvalliseksi tiedostonimeen."""
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", (ticker or "").strip().upper())
    return cleaned.strip("._") or "UNKNOWN"


def build_report_filename(ticker: str, now_local: Optional[datetime] = None) -> str:
    today_str, _ = _local_today_and_now(now_local)
    return f"{today_str}-{sanitize_report_ticker(ticker)}.md"


def build_report_url(
    filename: str,
    repo: Optional[str] = None,
    branch: Optional[str] = None,
) -> str:
    repo_slug = (repo or os.environ.get("GITHUB_REPOSITORY") or DEFAULT_GITHUB_REPO).strip().strip("/")
    branch_name = (branch or os.environ.get("GITHUB_REF_NAME") or DEFAULT_GITHUB_BRANCH).strip().strip("/")
    return f"https://github.com/{repo_slug}/blob/{branch_name}/reports/{filename}"


def _build_report_risk_notes(
    m: StockMetrics,
    ev: BuyEvaluation,
    thin_liquidity: bool,
) -> list[str]:
    notes: list[str] = []
    if thin_liquidity:
        notes.append(
            "**Ohut likviditeetti:** Kaupankäynti tapahtuu pääsession ulkopuolella, jolloin osto- ja myyntilaidan erotus (spread) voi olla leveä. Käytä rajahintatoimeksiantoa."
        )
    if (m.pe_forward is not None and m.pe_forward < 8.0) or (m.roic_pct is not None and m.roic_pct > 45.0):
        notes.append(
            "**Mahdollinen syklinen tulospiikki:** Poikkeuksellisen matala tuleva P/E tai erittäin korkea ROIC voi viitata suhdannehuippuun. Tarkista, kestääkö tulostaso heikommassa markkinassa."
        )
    rec_key = (m.recommendation or "").lower().replace("_", "").replace(" ", "")
    if any(tag in rec_key for tag in ("hold", "neutral", "underperform", "underweight", "sell")):
        rec_fi, _ = map_recommendation(m.recommendation)
        notes.append(
            f"**Mahdollinen arvoansa (value trap):** Analyytikkokonsensus on varovainen (**{rec_fi}**), vaikka kertoimet näyttävät edullisilta. Selvitä, hinnoitteleeko markkina kasvun hidastumista tai kilpailupainetta."
        )
    if m.sector and "financial" in m.sector.lower():
        notes.append(
            "**Rahoitus-/vakuutusalan tase:** Tämän toimialan taserakenne poikkeaa teollisuusyhtiöistä, joten EV/GP ja Net Debt / EBITDA eivät ole yksinään luotettavia vertailumittareita."
        )
    if ev.missing_fields:
        notes.append(
            f"**Puuttuvat tunnusluvut:** Seuraavia mittareita ei saatu Yahoo Financesta ({', '.join(ev.missing_fields)}). Pisteytys on skaalattu saatavilla oleviin lukuihin (datakattavuus {_format_coverage_pct(ev.data_coverage_pct)})."
        )
    notes.append(
        "**Kvantitatiivisen seulan rajoitukset:** Botti ei lue tuoreita tulosvaroituksia, oikeusjuttuja, johdon muutoksia tai toimialan murrosta. Tarkista viimeisimmät uutiset ja osavuosikatsaus."
    )
    return notes


def generate_buy_report_markdown(
    m: StockMetrics,
    ev: BuyEvaluation,
    session_label: str,
    thin_liquidity: bool,
    now_local: Optional[datetime] = None,
    market_context: Optional[MarketContext] = None,
    news_items: Optional[list[dict]] = None,
) -> str:
    """Rakentaa selkeän ja mobiiliystävällisen Markdown-ostoraportin 90+ signaalille."""
    _, now_dt = _local_today_and_now(now_local)
    curr = m.currency or "USD"
    price_txt = format_currency(m.price, curr)
    chg_txt = f"{m.change_pct:+.2f} %"
    cov_txt = _format_coverage_pct(ev.data_coverage_pct)
    rec_fi, _ = map_recommendation(m.recommendation)
    target_plain = format_target_price(m.target_price, m.price, curr)
    for tag in ("[green]", "[/green]", "[red]", "[/red]"):
        target_plain = target_plain.replace(tag, "")

    mcap_txt = format_market_cap(m.market_cap, curr) if m.market_cap is not None else "N/A"
    div_txt = format_dividend(m.dividend_yield) if m.dividend_yield is not None else "N/A"

    lines = [
        f"# 🟢 Ostoraportti: {m.name} ({m.ticker})",
        "",
        f"**Generoitu:** {now_dt.strftime('%d.%m.%Y klo %H:%M %Z')}  ",
        f"**Signaali:** 🟢 {ev.signal} | **Kokonaispisteet:** **{ev.score}/100** | **Datakattavuus:** **{cov_txt}**  ",
        f"**Hinta:** {price_txt} ({chg_txt}) | **Sessio:** {session_label}",
        "",
    ]
    lines.extend(format_market_environment_markdown(market_context))
    lines.extend([
        "## Yhteenveto",
        "",
        "| Mittari | Arvo |",
        "| :--- | :--- |",
        f"| Kokonaispisteet | **{ev.score}/100** |",
        f"| Datakattavuus | **{cov_txt}** |",
        f"| Hinta (päivän muutos) | {price_txt} ({chg_txt}) |",
        f"| Markkina-arvo | {mcap_txt} |",
        f"| Osinkotuotto | {div_txt} |",
        f"| Analyytikkokonsensus | {rec_fi} |",
        f"| Tavoitehinta (nousuvara) | {target_plain} |",
        f"| Toimiala | {m.sector or 'N/A'} |",
        "",
        "## Miksi osake ylitti 90/100-rajan?",
        "",
    ])

    if ev.reasons:
        for reason in ev.reasons:
            lines.append(f"- ✅ {reason}")
    else:
        lines.append("- ✅ Vahvat kvantitatiiviset perustekijät ilman punaisia lippuja.")

    pe_hist_txt = (
        f"{m.pe_current:.1f} (hist. ka {m.pe_hist_avg:.1f})"
        if (m.pe_current is not None and m.pe_hist_avg is not None)
        else (f"{m.pe_current:.1f} (hist. ka puuttuu)" if m.pe_current is not None else "N/A")
    )
    pe_fwd_txt = f"{m.pe_forward:.1f}" if m.pe_forward is not None else "N/A"
    evgp_txt = f"{m.ev_to_gross_profit:.1f}x" if m.ev_to_gross_profit is not None else "N/A"
    roic_txt = f"{m.roic_pct:.1f} %" if m.roic_pct is not None else "N/A"
    roe_txt = f"{m.roe_pct:.1f} %" if m.roe_pct is not None else "N/A"
    nd_txt = f"{m.net_debt_to_ebitda:.2f}x" if m.net_debt_to_ebitda is not None else "N/A"
    fcf_txt = "Positiivinen" if m.fcf_positive is True else ("Negatiivinen" if m.fcf_positive is False else "N/A")
    sma_txt = (
        f"Yli SMA200 ({m.sma200:.2f})" if (m.above_sma200 is True and m.sma200 is not None)
        else ("Yli SMA200" if m.above_sma200 is True
              else (f"Alle SMA200 ({m.sma200:.2f})" if (m.above_sma200 is False and m.sma200 is not None)
                    else ("Alle SMA200" if m.above_sma200 is False else "N/A")))
    )
    high_txt = f"{m.pct_below_52w_high:+.1f} %" if m.pct_below_52w_high is not None else "N/A"

    lines.extend([
        "",
        "### Keskeiset tunnusluvut",
        "",
        "| Tunnusluku | Arvo | Painoarvo |",
        "| :--- | :--- | :---: |",
        f"| Tuleva P/E | {pe_fwd_txt} | 12 p |",
        f"| Nykyinen P/E vs. historia | {pe_hist_txt} | 12 p |",
        f"| EV/GP | {evgp_txt} | 12 p |",
        f"| ROIC (pääoman tuotto) | {roic_txt} (ROE: {roe_txt}) | 18 p |",
        f"| Vapaa kassavirta (FCF) | {fcf_txt} | 15 p |",
        f"| Net Debt / EBITDA | {nd_txt} | 13 p |",
        f"| SMA200-trendi | {sma_txt} | 9 p |",
        f"| Etäisyys 52v huipusta | {high_txt} | 9 p |",
    ])

    if ev.missing_fields:
        lines.extend([
            "",
            f"> **Huom:** Puuttuvat mittarit ({', '.join(ev.missing_fields)}) on jätetty pois jakajasta, jotta pisteytys ({ev.score}/100) heijastaa saatavilla olevaa dataa ({cov_txt}).",
        ])

    lines.extend([
        "",
        "## Ajankohtaiset uutiset ja kasvu",
        "",
    ])
    growth_bits: list[str] = []
    if m.revenue_growth_pct is not None:
        growth_bits.append(f"**Liikevaihdon kasvu:** {m.revenue_growth_pct:+.1f} %")
    if m.earnings_growth_pct is not None:
        growth_bits.append(f"**Tuloskasvu:** {m.earnings_growth_pct:+.1f} %")
    upside_val = _target_upside_pct(m)
    if upside_val is not None:
        growth_bits.append(f"**Analyytikkojen nousuvara:** {upside_val:+.1f} %")
    if growth_bits:
        lines.append(" | ".join(growth_bits))
        lines.append("")
    if news_items:
        for item in news_items[:3]:
            n_title = str(item.get("title", "")).strip()
            if not n_title:
                continue
            n_url = str(item.get("url", "")).strip()
            n_pub = str(item.get("published", "")).strip()
            prefix = f"({n_pub}) " if n_pub else ""
            if n_url:
                lines.append(f"- {prefix}[{n_title}]({n_url})")
            else:
                lines.append(f"- {prefix}{n_title}")
    else:
        lines.append("*Tuoreita uutisotsikoita ei ollut saatavilla raportin luontihetkellä.*")

    lines.extend([
        "",
        "## Keskeiset riskit ja huomioitavat asiat",
        "",
    ])
    for note in _build_report_risk_notes(m, ev, thin_liquidity):
        lines.append(f"- ⚠️ {note}")

    lines.extend([
        "",
        "## Toimintamalli jatkoon",
        "",
        "1. **Tarkista uutiset ja osavuosikatsaus:** Lue yhtiön viimeisin tulosjulkistus ja varmista, ettei taustalla ole tuoretta tulosvaroitusta tai rakenteellista ongelmaa.",
        "2. **Selvitä edullisuuden syy:** Arvioi, onko kyse tilapäisestä kurssireaktiosta vai syklisestä huipputuloksesta / kiristyvästä kilpailusta.",
        "3. **Mitoita positio ja hajautus:** Älä keskitä liikaa yksittäiseen yhtiöön tai toimialaan — harkitse porrastettua ostoa.",
        "4. **Käytä rajahintatoimeksiantoa (limit order):** Aseta toimeksiantoon selkeä enimmäishinta, erityisesti pääsession ulkopuolella tai ulkomaisissa pörsseissä.",
        "5. **Seuraa sijoitusteesiä:** Aseta etukäteen ehdot, joiden perusteella lisäät tai vähennät (esim. käänne kassavirrassa, velkaantumisessa tai SMA200-trendissä).",
        "",
    ])
    lines.extend(format_news_and_checklist_markdown(m.ticker, m.name, m.next_earnings_date, now_dt.date()))
    lines.extend([
        "---",
        "*Tämä raportti on luotu automaattisesti kvantitatiivisen seulan perusteella eikä se ole sijoitusneuvonta. Tee aina oma arviointi ennen sijoituspäätöstä.*",
        "",
    ])
    return "\n".join(lines)


def write_buy_report(
    m: StockMetrics,
    ev: BuyEvaluation,
    session_label: str,
    thin_liquidity: bool,
    reports_dir: Path = REPORTS_DIR,
    now_local: Optional[datetime] = None,
    market_context: Optional[MarketContext] = None,
    news_items: Optional[list[dict]] = None,
) -> Path:
    """Kirjoittaa 90+ ostoraportin reports/-kansioon ja palauttaa tiedostopolun."""
    reports_dir.mkdir(parents=True, exist_ok=True)
    target = reports_dir / build_report_filename(m.ticker, now_local)
    content = generate_buy_report_markdown(
        m,
        ev,
        session_label,
        thin_liquidity,
        now_local,
        market_context=market_context,
        news_items=news_items,
    )
    target.write_text(content, encoding="utf-8")
    return target


def publish_reports_to_git(
    report_paths: list[Path],
    repo_root: Optional[Path] = None,
    remote: str = "origin",
    branch: Optional[str] = None,
) -> bool:
    """Commitoi ja puskee generoidut raporttitiedostot Git-repoon."""
    if not report_paths:
        return True

    cwd = (repo_root if repo_root is not None else Path.cwd()).resolve()
    target_branch = (branch or os.environ.get("GITHUB_REF_NAME") or DEFAULT_GITHUB_BRANCH).strip()

    rel_paths: list[str] = []
    for p in report_paths:
        resolved = p.resolve()
        try:
            rel_paths.append(str(resolved.relative_to(cwd)))
        except ValueError:
            rel_paths.append(str(p))

    def _run_git(args: list[str]) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["git"] + args,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            check=False,
        )

    # Varmista git-tekijätiedot (esim. GitHub Actions -ympäristössä)
    if not _run_git(["config", "user.name"]).stdout.strip():
        _run_git(["config", "user.name", "github-actions[bot]"])
    if not _run_git(["config", "user.email"]).stdout.strip():
        _run_git(["config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com"])

    add_res = _run_git(["add", "--"] + rel_paths)
    if add_res.returncode != 0:
        print(f"⚠️  Raporttien git add epäonnistui: {add_res.stderr.strip()}")
        return False

    # Ei uusia muutoksia -> idempotentti onnistuminen
    diff_res = _run_git(["diff", "--cached", "--quiet", "--"] + rel_paths)
    if diff_res.returncode == 0:
        return True

    has_paper_data = any(Path(rp).name == "paper_trades.json" for rp in rel_paths)
    report_only_names = [Path(rp).stem for rp in rel_paths if Path(rp).name != "paper_trades.json"]
    if has_paper_data and report_only_names:
        label = ", ".join(report_only_names[:3])
        if len(report_only_names) > 3:
            label += f" (+{len(report_only_names) - 3})"
        commit_msg = f"chore(reports): päivitä raportit ja paper trading ({label})"
    elif has_paper_data:
        commit_msg = "chore(paper-trading): päivitä paper_trades.json"
    else:
        tickers_label = ", ".join(report_only_names[:3])
        if len(report_only_names) > 3:
            tickers_label += f" (+{len(report_only_names) - 3})"
        commit_msg = f"chore(reports): lisää ostoraportti {tickers_label}"
    commit_res = _run_git(["commit", "-m", commit_msg])
    if commit_res.returncode != 0:
        print(f"⚠️  Raporttien git commit epäonnistui: {commit_res.stderr.strip() or commit_res.stdout.strip()}")
        return False

    push_res = _run_git(["push", remote, f"HEAD:{target_branch}"])
    if push_res.returncode != 0:
        _run_git(["pull", "--rebase", "--autostash", remote, target_branch])
        push_res = _run_git(["push", remote, f"HEAD:{target_branch}"])
        if push_res.returncode != 0:
            print(f"⚠️  Raporttien git push epäonnistui: {push_res.stderr.strip() or push_res.stdout.strip()}")
            return False

    return True


# --- 5. NTFY-LÄHETYS (AUTOMAATTINEN 90+ HÄLYTYS + KLO 20:00 ILTAKATSAUS) ---
def send_ntfy_message(
    topic_url: str,
    title: str,
    body: str,
    priority: str = "default",
    tags: Optional[list[str]] = None,
    token: Optional[str] = None,
    click_url: Optional[str] = None,
) -> None:
    encoded_title = title if title.isascii() else Header(title, "utf-8").encode()
    headers = {
        "Title": encoded_title,
        "Priority": priority,
    }
    if tags:
        headers["Tags"] = ",".join(tags)
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if click_url:
        headers["Click"] = click_url

    response = requests.post(topic_url, data=body.encode("utf-8"), headers=headers, timeout=10)
    response.raise_for_status()


def is_evening_digest_window(now_local: Optional[datetime] = None) -> bool:
    """True klo 20:00–20:59 Suomen aikaa (EET/EEST)."""
    dt = (now_local or datetime.now(LOCAL_TZ)).astimezone(LOCAL_TZ)
    return dt.hour == 20


def _analyst_consensus_rank(rec: Optional[str]) -> int:
    key = str(rec or "").lower().replace("_", "").replace(" ", "")
    if "strongbuy" in key:
        return 4
    if "buy" in key:
        return 3
    if "outperform" in key or "overweight" in key:
        return 2
    if "underperform" in key or "underweight" in key or "sell" in key:
        return -2
    if "hold" in key or "neutral" in key:
        return 0
    return 1  # tuntematon / None ei ohita ostosuositusta muttei myöskään estä


def _is_sell_consensus(rec: Optional[str]) -> bool:
    key = str(rec or "").lower().replace("_", "").replace(" ", "")
    return any(tag in key for tag in ("sell", "underperform", "underweight"))


def _buy_candidate_sort_key(m: StockMetrics, ev: BuyEvaluation) -> tuple:
    ret_metric = m.roic_pct if m.roic_pct is not None else (m.roe_pct if m.roe_pct is not None else 0.0)
    return (
        ev.score,
        ev.data_coverage_pct,
        _analyst_consensus_rank(m.recommendation),
        round(float(ret_metric), 2),
    )


def _buy_alert_on_cooldown(
    ticker: str,
    history: dict[str, dict],
    paper_store: Optional[dict],
    now_local: datetime,
    cooldown_days: int,
) -> bool:
    """
    Tarkistaa sekä alert_history.jsonin että pysyvän data/paper_trades.jsonin
    (mukaan lukien saman yhtiön rinnakkaiset osakesarjat kuten FOX/FOXA).
    """
    target_key = canonical_company_key(ticker)
    today_date = now_local.astimezone(LOCAL_TZ).date()
    effective_days = max(1, int(cooldown_days))

    for h_key, entry in history.items():
        if not isinstance(entry, dict) or h_key.startswith("__"):
            continue
        if canonical_company_key(h_key) != target_key:
            continue
        raw_date = str(entry.get("date", ""))[:10]
        try:
            prev_date = date.fromisoformat(raw_date)
        except ValueError:
            continue
        if 0 <= (today_date - prev_date).days < effective_days:
            return True

    latest_pt = latest_buy_alert_date_for_ticker(paper_store, ticker, canonical_fn=canonical_company_key)
    if latest_pt is not None and 0 <= (today_date - latest_pt).days < effective_days:
        return True
    return False


def _count_buy_alerts_sent_today(
    history: dict[str, dict],
    paper_store: Optional[dict],
    now_local: datetime,
) -> int:
    today_str, _ = _local_today_and_now(now_local)
    sent_keys: set[str] = set()
    for h_key, entry in history.items():
        if isinstance(entry, dict) and not h_key.startswith("__") and entry.get("date") == today_str:
            sent_keys.add(canonical_company_key(h_key))
    if isinstance(paper_store, dict):
        for trade in paper_store.get("trades", []):
            if trade.get("date") == today_str:
                sent_keys.add(canonical_company_key(str(trade.get("ticker", ""))))
    return len(sent_keys)


def is_evening_digest_due(
    history: dict[str, dict],
    paper_store: Optional[dict],
    now_local: Optional[datetime] = None,
) -> bool:
    """True arkipäivinä klo 20:00 jälkeen, jos päivän iltakatsausta ei ole vielä lähetetty (sietää cron-viiveet)."""
    dt = (now_local or datetime.now(LOCAL_TZ)).astimezone(LOCAL_TZ)
    if dt.weekday() >= 5 or dt.hour < 20:
        return False
    today_str = dt.strftime("%Y-%m-%d")
    if not can_send_evening_digest_today(history, dt):
        return False
    if isinstance(paper_store, dict) and paper_store.get("last_evening_digest_date") == today_str:
        return False
    return True


def _is_quiet_hours(now_local: datetime) -> bool:
    dt = now_local.astimezone(LOCAL_TZ)
    return dt.hour >= QUIET_HOURS_START or dt.hour < QUIET_HOURS_END


def run_automatic_bot(
    topic_url: str,
    stocks: list[StockMetrics],
    force_evening_digest: bool = False,
    token: Optional[str] = None,
    now_local: Optional[datetime] = None,
    history_path: Optional[Path] = None,
    confirm_stock_fn: Optional[Callable[[str], Optional[StockMetrics]]] = None,
    reports_dir: Optional[Path] = None,
    publish_reports_fn: Optional[Callable[[list[Path]], bool]] = None,
    report_repo: Optional[str] = None,
    report_branch: Optional[str] = None,
    paper_trades_path: Optional[Path] = None,
    market_context_fn: Optional[Callable[[StockMetrics], Optional[MarketContext]]] = None,
    spy_price_fn: Optional[Callable[[], Optional[float]]] = None,
    nordnet_only: bool = False,
    buy_cooldown_days: int = 1,
    max_daily_buy_alerts: Optional[int] = None,
    exit_warning_cooldown_days: int = 1,
    skip_sell_consensus: bool = False,
    use_sticky_evening_digest: bool = False,
    nordnet_hours_only: bool = False,
    news_fetcher_fn: Optional[Callable[[str, int], list[dict]]] = None,
) -> None:
    """
    Täysin automaattinen ajosilmukka:
    1) Suodattaa seurantalistan EXCLUDED_TICKERS- sekä (nordnet_only=True) Nordnet-tuettujen pörssien mukaan.
    2) Lähettää enintään max_daily_buy_alerts uutta 90+ OSTOHÄLYTYSTÄ päivässä parhausjärjestyksessä
       (pysyvä cooldown alert_history.jsonista + data/paper_trades.jsonista, ei tupla-osakesarjoja).
       Kirjoittaa ja julkaisee Markdown-raportit ennen ntfy-ilmoitusta Click-linkkeineen.
    3) Tarkistaa paper_trades.jsonin aktiiviset osakkeet yksilöllisesti tickeriä kohden exit-varoituksille
       (7 pv cooldown samoille varoitussyille kun exit_warning_cooldown_days=7).
    4) Lähettää iltapörssikatsauksen kerran päivässä klo 20:00 jälkeen ja päivittää paper trading -tuotot.
    """
    current_local = (now_local or datetime.now(LOCAL_TZ)).astimezone(LOCAL_TZ)
    session_label, session_open, thin_liquidity = get_us_session_info(current_local)
    hist_target = history_path if history_path is not None else HISTORY_FILE
    history = load_alert_history(hist_target)

    evaluated: list[tuple[StockMetrics, BuyEvaluation]] = []
    for m in stocks:
        if m.ticker.strip().upper() in EXCLUDED_TICKERS:
            continue
        evaluated.append((m, evaluate_buy_opportunity(m)))

    paper_store: Optional[dict] = None
    if paper_trades_path is not None:
        paper_store = load_paper_trades(paper_trades_path)

    cached_spy_price: Optional[float] = None
    spy_fetched = False

    def _get_spy_price() -> Optional[float]:
        nonlocal cached_spy_price, spy_fetched
        if spy_fetched:
            return cached_spy_price
        spy_fetched = True
        if spy_price_fn is not None:
            try:
                cached_spy_price = _safe_float(spy_price_fn())
            except Exception:
                cached_spy_price = None
        return cached_spy_price

    # A. Automaattiset 90+ ostohälytykset (Nordnet-suodatus, cooldown, päiväkatto ja parhausjärjestys)
    sent_today = _count_buy_alerts_sent_today(history, paper_store, current_local)
    remaining_today = (
        None if max_daily_buy_alerts is None else max(0, int(max_daily_buy_alerts) - sent_today)
    )

    candidate_tuples: list[tuple[int, StockMetrics, BuyEvaluation, str, bool]] = []
    if remaining_today is None or remaining_today > 0:
        for idx, (m, ev) in enumerate(evaluated):
            if nordnet_only and not is_nordnet_tradable(m.ticker):
                continue
            if skip_sell_consensus and _is_sell_consensus(m.recommendation):
                continue
            if (
                ev.signal != "OSTA"
                or ev.score < BUY_SCORE_THRESHOLD
                or ev.red_flags
                or _buy_alert_on_cooldown(m.ticker, history, paper_store, current_local, buy_cooldown_days)
            ):
                continue

            stock_session_label, stock_session_open, stock_thin = get_stock_session_info(
                m.ticker, current_local, nordnet_hours_only=nordnet_hours_only
            )
            if not stock_session_open:
                continue
            candidate_tuples.append((idx, m, ev, stock_session_label, stock_thin))

    candidate_tuples.sort(key=lambda item: _buy_candidate_sort_key(item[1], item[2]), reverse=True)

    pending_alerts: list[tuple[StockMetrics, BuyEvaluation, str, bool]] = []
    seen_company_keys: set[str] = set()
    for idx, m, ev, stock_session_label, stock_thin in candidate_tuples:
        if remaining_today is not None and len(pending_alerts) >= remaining_today:
            break
        comp_key = canonical_company_key(m.ticker)
        if comp_key in seen_company_keys:
            continue

        alert_m, alert_ev = m, ev
        if confirm_stock_fn is not None:
            confirmed_m = confirm_stock_fn(m.ticker)
            if confirmed_m is None:
                continue
            confirmed_ev = evaluate_buy_opportunity(confirmed_m)
            evaluated[idx] = (confirmed_m, confirmed_ev)
            if skip_sell_consensus and _is_sell_consensus(confirmed_m.recommendation):
                continue
            if (
                confirmed_ev.signal != "OSTA"
                or confirmed_ev.score < BUY_SCORE_THRESHOLD
                or confirmed_ev.red_flags
            ):
                continue
            alert_m, alert_ev = confirmed_m, confirmed_ev

        seen_company_keys.add(comp_key)
        pending_alerts.append((alert_m, alert_ev, stock_session_label, stock_thin))

    written_reports: dict[str, Path] = {}
    news_by_ticker: dict[str, list[dict]] = {}
    published = False
    if pending_alerts:
        files_to_publish: list[Path] = []
        contexts_by_ticker: dict[str, Optional[MarketContext]] = {}
        for alert_m, _, _, _ in pending_alerts:
            sym_u = alert_m.ticker.strip().upper()
            if news_fetcher_fn is not None:
                try:
                    news_by_ticker[sym_u] = news_fetcher_fn(sym_u, 3) or []
                except Exception:
                    news_by_ticker[sym_u] = []
        if reports_dir is not None:
            for alert_m, alert_ev, stock_session_label, stock_thin in pending_alerts:
                sym_u = alert_m.ticker.strip().upper()
                ctx: Optional[MarketContext] = None
                if market_context_fn is not None:
                    try:
                        ctx = market_context_fn(alert_m)
                    except Exception:
                        ctx = None
                contexts_by_ticker[sym_u] = ctx
                rpath = write_buy_report(
                    alert_m,
                    alert_ev,
                    stock_session_label,
                    stock_thin,
                    reports_dir=reports_dir,
                    now_local=current_local,
                    market_context=ctx,
                    news_items=news_by_ticker.get(sym_u),
                )
                written_reports[sym_u] = rpath
                files_to_publish.append(rpath)

        if paper_store is not None and paper_trades_path is not None:
            for alert_m, alert_ev, _, _ in pending_alerts:
                sym_u = alert_m.ticker.strip().upper()
                rpath = written_reports.get(sym_u)
                rname = rpath.name if rpath is not None else None
                rurl = build_report_url(rname, repo=report_repo, branch=report_branch) if rname else None
                ctx_s = contexts_by_ticker.get(sym_u)
                spy_entry = (
                    ctx_s.spy.price
                    if (ctx_s is not None and ctx_s.spy is not None and ctx_s.spy.price is not None)
                    else _get_spy_price()
                )
                record_paper_trade(
                    paper_store,
                    ticker=sym_u,
                    name=alert_m.name,
                    score=alert_ev.score,
                    entry_price=alert_m.price,
                    spy_entry_price=spy_entry,
                    report_filename=rname,
                    report_url=rurl,
                    currency=alert_m.currency,
                    now_local=current_local,
                )
            save_paper_trades(paper_store, paper_trades_path)
            files_to_publish.append(paper_trades_path)
            if reports_dir is not None:
                summary_path = write_paper_trading_summary(paper_store, reports_dir, current_local)
                files_to_publish.append(summary_path)

        if files_to_publish and publish_reports_fn is not None:
            published = bool(publish_reports_fn(files_to_publish))

    alerts_sent = 0
    for alert_m, alert_ev, stock_session_label, stock_thin in pending_alerts:
        sym_u = alert_m.ticker.strip().upper()
        thesis_txt = build_timely_buy_thesis(alert_m, alert_ev)
        catalyst_txt = build_timely_catalyst_line(
            alert_m,
            news_by_ticker.get(sym_u),
            stock_session_label,
            stock_thin,
            now_local=current_local,
        )
        curr_sym = "€" if str(alert_m.currency or "").upper() == "EUR" else ("$" if str(alert_m.currency or "").upper() == "USD" else (alert_m.currency or ""))
        price_disp = f"{alert_m.price:.2f} {curr_sym}".strip()

        rpath = written_reports.get(sym_u)
        report_url: Optional[str] = None
        alert_lines = [
            f"{alert_m.name} ({alert_m.ticker}) — {alert_ev.score}/100 p (data {alert_ev.data_coverage_pct:.0f} %) | {price_disp} ({alert_m.change_pct:+.1f} %)",
            f"Syyt: {thesis_txt}",
            f"Nyt: {catalyst_txt}",
        ]
        if rpath is not None:
            if published:
                report_url = build_report_url(rpath.name, repo=report_repo, branch=report_branch)
                alert_lines.append(f"📄 Raportti: {report_url}")
            else:
                alert_lines.append(f"📄 Paikallinen raportti: reports/{rpath.name}")

        alert_body = "\n".join(alert_lines)
        buy_priority = "default" if (nordnet_hours_only and _is_quiet_hours(current_local)) else "urgent"
        send_ntfy_message(
            topic_url=topic_url,
            title=f"OSTOHÄLYTYS: {alert_m.ticker} ({alert_ev.score}/100)",
            body=alert_body,
            priority=buy_priority,
            tags=["rotating_light", "chart_with_upwards_trend"],
            token=token,
            click_url=report_url,
        )
        record_buy_alert_sent(
            alert_m.ticker,
            alert_ev.score,
            history,
            current_local,
            report_url=report_url,
        )
        alerts_sent += 1

    if alerts_sent:
        save_alert_history(history, hist_target)

    # A2. Exit- / luopumisvaroitukset vain aktiivisille (active) paper trading -osakkeille
    # Deduplikointi tehdään tickeriä kohden (ei per duplikaattikauppa) ja pysyvästi paper_trades.jsonista.
    exit_warnings_sent = 0
    if paper_store is not None and paper_trades_path is not None:
        eval_by_sym = {m.ticker.strip().upper(): (m, ev) for m, ev in evaluated}
        latest_active_by_sym: dict[str, dict] = {}
        for trade in paper_store.get("trades", []):
            if trade.get("status") != "active":
                continue
            sym_u = str(trade.get("ticker", "")).strip().upper()
            if not sym_u:
                continue
            prev_t = latest_active_by_sym.get(sym_u)
            if prev_t is None or str(trade.get("date", "")) >= str(prev_t.get("date", "")):
                latest_active_by_sym[sym_u] = trade

        pending_exits: list[tuple[dict, StockMetrics, BuyEvaluation, list[str]]] = []
        for sym_u, trade in latest_active_by_sym.items():
            if nordnet_only and not is_nordnet_tradable(sym_u):
                continue
            if nordnet_hours_only:
                _, stock_open, _ = get_stock_session_info(sym_u, current_local, nordnet_hours_only=True)
                if not stock_open:
                    continue
            if not can_send_exit_warning_today(sym_u, history, current_local):
                continue
            pair = eval_by_sym.get(sym_u)
            if pair is None:
                continue
            cand_m, cand_ev = pair
            reasons = evaluate_exit_warning(trade, cand_m, cand_ev)
            if not reasons:
                continue
            if has_recent_exit_warning_for_reasons(
                paper_store, sym_u, reasons, current_local, cooldown_days=exit_warning_cooldown_days
            ):
                continue
            if confirm_stock_fn is not None:
                confirmed_m = confirm_stock_fn(sym_u)
                if confirmed_m is not None:
                    confirmed_ev = evaluate_buy_opportunity(confirmed_m)
                    reasons = evaluate_exit_warning(trade, confirmed_m, confirmed_ev)
                    if not reasons:
                        continue
                    if has_recent_exit_warning_for_reasons(
                        paper_store, sym_u, reasons, current_local, cooldown_days=exit_warning_cooldown_days
                    ):
                        continue
                    cand_m, cand_ev = confirmed_m, confirmed_ev
            pending_exits.append((trade, cand_m, cand_ev, reasons))

        if pending_exits:
            exit_files: list[Path] = []
            exit_report_paths: dict[str, Path] = {}
            today_str, _ = _local_today_and_now(current_local)
            for trade, cand_m, cand_ev, reasons in pending_exits:
                sym_u = cand_m.ticker.strip().upper()
                entry_p = _safe_float(trade.get("entry_price"))
                ret_pct = (
                    round(((cand_m.price - entry_p) / entry_p) * 100.0, 2)
                    if (entry_p is not None and entry_p > 0 and cand_m.price > 0)
                    else None
                )
                trade["current_price"] = round(float(cand_m.price), 4)
                trade["return_pct"] = ret_pct
                trade["last_updated_date"] = today_str
                trade.setdefault("warnings", []).append({
                    "date": today_str,
                    "score": int(cand_ev.score),
                    "price": round(float(cand_m.price), 4),
                    "return_pct": ret_pct,
                    "reasons": list(reasons),
                    "reason_keys": [classify_exit_reason_key(r) for r in reasons],
                })

                if reports_dir is not None:
                    rname = trade.get("report_filename") or build_report_filename(sym_u, current_local)
                    rpath = reports_dir / rname
                    append_exit_warning_to_report(
                        rpath,
                        ticker=sym_u,
                        name=cand_m.name,
                        price=cand_m.price,
                        currency=cand_m.currency or trade.get("currency") or "USD",
                        return_pct=ret_pct,
                        score=cand_ev.score,
                        reasons=reasons,
                        now_local=current_local,
                    )
                    trade["report_filename"] = rname
                    exit_report_paths[sym_u] = rpath
                    exit_files.append(rpath)

            save_paper_trades(paper_store, paper_trades_path)
            exit_files.append(paper_trades_path)
            if reports_dir is not None:
                exit_files.append(write_paper_trading_summary(paper_store, reports_dir, current_local))

            exit_published = bool(publish_reports_fn(exit_files)) if publish_reports_fn is not None else False
            for trade, cand_m, cand_ev, reasons in pending_exits:
                sym_u = cand_m.ticker.strip().upper()
                rpath = exit_report_paths.get(sym_u)
                ret_pct = trade.get("return_pct")
                ret_txt = f"{ret_pct:+.2f} %" if ret_pct is not None else "N/A"
                report_url = None
                warn_lines = [
                    f"{cand_m.name} ({sym_u}) — {cand_ev.score}/100 p | {cand_m.price:.2f} ({ret_txt})",
                    f"Syyt: {' | '.join(reasons)}",
                ]
                if rpath is not None:
                    if exit_published:
                        report_url = build_report_url(rpath.name, repo=report_repo, branch=report_branch)
                        warn_lines.append(f"📄 Raportti: {report_url}")
                    else:
                        warn_lines.append(f"📄 Paikallinen raportti: reports/{rpath.name}")

                warn_body = "\n".join(warn_lines)
                send_ntfy_message(
                    topic_url=topic_url,
                    title=f"VAROITUS / LUOPUMISTARKISTUS: {sym_u}",
                    body=warn_body,
                    priority="high",
                    tags=["warning", "chart_with_downwards_trend"],
                    token=token,
                    click_url=report_url,
                )
                record_exit_warning_sent(sym_u, reasons, history, current_local, report_url=report_url)
                exit_warnings_sent += 1
            save_alert_history(history, hist_target)

    # B. Automaattinen iltapörssikatsaus klo 20:00 jälkeen (max 1x/päivä) + päivittäinen paper trading -päivitys
    digest_sent = False
    today_str, _ = _local_today_and_now(current_local)
    if use_sticky_evening_digest:
        should_send_digest = force_evening_digest or is_evening_digest_due(history, paper_store, current_local)
    else:
        should_send_digest = force_evening_digest or (
            is_evening_digest_window(current_local)
            and can_send_evening_digest_today(history, current_local)
        )
    if should_send_digest:
        paper_summary_url: Optional[str] = None
        if paper_store is not None and paper_trades_path is not None and paper_store.get("trades"):
            price_map = {m.ticker.strip().upper(): m.price for m, _ in evaluated if m.price and m.price > 0}
            update_paper_trades(paper_store, price_map, _get_spy_price(), current_local)
            paper_store["last_evening_digest_date"] = today_str
            paper_store["last_paper_update_date"] = today_str
            save_paper_trades(paper_store, paper_trades_path)
            digest_files: list[Path] = [paper_trades_path]
            if reports_dir is not None:
                summary_path = write_paper_trading_summary(paper_store, reports_dir, current_local)
                digest_files.append(summary_path)
            digest_published = bool(publish_reports_fn(digest_files)) if publish_reports_fn is not None else False
            if digest_published and reports_dir is not None:
                paper_summary_url = build_report_url(
                    PAPER_TRADING_REPORT_FILENAME,
                    repo=report_repo,
                    branch=report_branch,
                )

        top_sorted = sorted(evaluated, key=lambda pair: _buy_candidate_sort_key(pair[0], pair[1]), reverse=True)
        lines = [f"Iltakatsaus ({session_label}, {len(evaluated)} osaketta)"]
        if not top_sorted:
            lines.append("Ei seurattavia osakkeita.")
        else:
            top1_m, top1_ev = top_sorted[0]
            top1_thesis = build_timely_buy_thesis(top1_m, top1_ev)
            lines.append(
                f"- {top1_m.ticker}: {top1_ev.signal} ({top1_ev.score}/100) | {top1_thesis}"
            )
            if len(top_sorted) >= 2:
                runner_parts = []
                for m, ev in top_sorted[1:4]:
                    pe_bit = f", P/E {m.pe_forward:.1f}" if (m.pe_forward is not None and m.pe_forward > 0) else ""
                    runner_parts.append(f"{m.ticker} {ev.score}/100{pe_bit}")
                lines.append(f"Kärki: {', '.join(runner_parts)}")
        if paper_summary_url:
            lines.append(f"📈 Paper trading: {paper_summary_url}")

        send_ntfy_message(
            topic_url=topic_url,
            title="Iltapörssikatsaus (20:00)",
            body="\n".join(lines),
            priority="default",
            tags=["newspaper"],
            token=token,
            click_url=paper_summary_url,
        )
        record_evening_digest_sent(history, current_local)
        digest_sent = True
    elif (
        use_sticky_evening_digest
        and paper_store is not None
        and paper_trades_path is not None
        and paper_store.get("trades")
        and current_local.weekday() < 5
        and paper_store.get("last_paper_update_date") != today_str
    ):
        # Päivitetään paper trading -tuotot ja 7/30/90 pv välietapit myös jos iltakatsaus jäi välistä cron-viiveen vuoksi.
        price_map = {m.ticker.strip().upper(): m.price for m, _ in evaluated if m.price and m.price > 0}
        update_paper_trades(paper_store, price_map, _get_spy_price(), current_local)
        paper_store["last_paper_update_date"] = today_str
        save_paper_trades(paper_store, paper_trades_path)
        daily_files: list[Path] = [paper_trades_path]
        if reports_dir is not None:
            daily_files.append(write_paper_trading_summary(paper_store, reports_dir, current_local))
        if publish_reports_fn is not None:
            publish_reports_fn(daily_files)

    save_alert_history(history, hist_target)

    print(
        f"🤖 Botti ajettu ({current_local.strftime('%d.%m.%Y %H:%M %Z')} | {session_label}) — "
        f"arvioitu {len(evaluated)} osaketta, ostohälytyksiä {alerts_sent}, "
        f"luopumisvaroituksia {exit_warnings_sent}, iltakatsaus {'lähetetty' if digest_sent else 'ohitettu'}."
    )


# --- 6. LAAJAN UNIVERSUMIN MASSAHINTA- & VÄLIMUISTIHAKU ---
def load_fundamentals_cache(path: Optional[Path] = None) -> dict[str, dict]:
    target = path if path is not None else FUNDAMENTALS_CACHE_FILE
    if not target.exists():
        return {}
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, OSError):
        return {}


def save_fundamentals_cache(cache: dict[str, dict], path: Optional[Path] = None) -> None:
    target = path if path is not None else FUNDAMENTALS_CACHE_FILE
    target.write_text(json.dumps(cache, indent=2, ensure_ascii=False), encoding="utf-8")


def is_cache_entry_fresh(entry: Optional[dict], now_utc: Optional[datetime] = None) -> bool:
    if not isinstance(entry, dict):
        return False
    updated_raw = entry.get("updated_at")
    if not updated_raw:
        return False
    try:
        updated_dt = datetime.fromisoformat(str(updated_raw).replace("Z", "+00:00"))
        if updated_dt.tzinfo is None:
            updated_dt = updated_dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return False
    ttl_hours = _safe_float(entry.get("ttl_hours")) or FUNDAMENTALS_TTL_HOURS
    current_utc = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    age_hours = (current_utc - updated_dt.astimezone(timezone.utc)).total_seconds() / 3600.0
    return 0.0 <= age_hours < ttl_hours


def _extract_series_from_download(df, symbol: str, field_name: str = "Close"):
    """Poimii yksittäisen osakkeen hintasarjan sekä MultiIndex- että yksitasoisesta yf.download-tuloksesta."""
    if df is None or getattr(df, "empty", True):
        return None
    try:
        if getattr(df.columns, "nlevels", 1) > 1:
            if symbol in df.columns.get_level_values(0):
                sub = df[symbol]
                return sub[field_name].dropna() if field_name in sub.columns else None
            return None
        return df[field_name].dropna() if field_name in df.columns else None
    except Exception:
        return None


def fetch_bulk_prices(
    symbols: list[str],
    include_extended: bool = False,
    chunk_size: int = BULK_PRICE_CHUNK_SIZE,
    sleep_seconds: float = 0.75,
) -> dict[str, dict]:
    """Hakee tuoreimmat kurssit ja päivän muutoksen erissä yf.download()-massahaulla."""
    import yfinance as yf

    prices: dict[str, dict] = {}
    clean_symbols = [s.strip().upper() for s in symbols if s and s.strip()]
    if not clean_symbols:
        return prices

    step = max(1, int(chunk_size))
    for i in range(0, len(clean_symbols), step):
        chunk = clean_symbols[i : i + step]
        try:
            df = yf.download(
                chunk,
                period="5d",
                interval="1d",
                group_by="ticker",
                auto_adjust=False,
                progress=False,
                threads=True,
            )
            for sym in chunk:
                series = _extract_series_from_download(df, sym, "Close")
                if series is None or len(series) == 0:
                    continue
                last_price = _safe_float(series.iloc[-1])
                if last_price is None or last_price <= 0:
                    continue
                prev_close = _safe_float(series.iloc[-2]) if len(series) >= 2 else None
                chg_pct = (
                    ((last_price - prev_close) / prev_close) * 100.0
                    if (prev_close is not None and prev_close > 0)
                    else 0.0
                )
                prices[sym] = {
                    "price": last_price,
                    "prev_close": prev_close,
                    "reg_close": last_price,
                    "change_pct": round(chg_pct, 4),
                }
        except Exception as e:
            print(f"⚠️  Virhe massahintahaussa (erä {i // step + 1}): {e}")

        if include_extended:
            ext_chunk = [sym for sym in chunk if "." not in sym]
            if ext_chunk:
                try:
                    ext_df = yf.download(
                        ext_chunk,
                        period="2d",
                        interval="15m",
                        prepost=True,
                        group_by="ticker",
                        auto_adjust=False,
                        progress=False,
                        threads=True,
                    )
                    for sym in ext_chunk:
                        if sym not in prices:
                            continue
                        ext_series = _extract_series_from_download(ext_df, sym, "Close")
                        if ext_series is None or len(ext_series) == 0:
                            continue
                        ext_price = _safe_float(ext_series.iloc[-1])
                        if ext_price is None or ext_price <= 0:
                            continue
                        ref_close = prices[sym].get("reg_close") or prices[sym].get("prev_close")
                        prices[sym]["price"] = ext_price
                        if ref_close is not None and ref_close > 0:
                            prices[sym]["change_pct"] = round(((ext_price - ref_close) / ref_close) * 100.0, 4)
                except Exception as e:
                    print(f"⚠️  Virhe laajennettujen tuntien hintahaussa (erä {i // step + 1}): {e}")

        if i + step < len(clean_symbols) and sleep_seconds > 0:
            time.sleep(sleep_seconds)

    return prices


def _extract_fundamental_snapshot(
    symbol: str,
    fetch_statements: bool = True,
    is_priority: bool = False,
) -> Optional[dict]:
    """Hakee yksittäisen osakkeen tunnusluvut välimuistiin kevyellä retry/backoffilla."""
    import yfinance as yf

    last_err = None
    for attempt in range(2):
        try:
            ticker = yf.Ticker(symbol)
            info = ticker.info or {}
            if not info:
                return None

            base_fund = _compute_fundamentals_from_info(
                info,
                ticker if (fetch_statements and is_priority) else None,
                fetch_statements=(fetch_statements and is_priority),
            )

            # Haetaan raskaampi tuloslaskelma/tase (ROIC) ei-prioriteettiosakkeille vain lupaaville ehdokkaille
            if fetch_statements and not is_priority:
                price_num = _safe_float(info.get("currentPrice") or info.get("regularMarketPrice"))
                high52 = base_fund["fifty_two_high"]
                sma200 = base_fund["sma200"]
                pre_metrics = StockMetrics(
                    ticker=symbol,
                    name=info.get("shortName") or symbol,
                    price=price_num if price_num is not None else 0.0,
                    change_pct=0.0,
                    pe_current=base_fund["trailing_pe"],
                    pe_forward=base_fund["forward_pe"],
                    pe_hist_avg=base_fund["pe_hist_avg"],
                    roe_pct=base_fund["roe_pct"],
                    net_debt_to_ebitda=base_fund["net_debt_to_ebitda"],
                    fcf_positive=base_fund["fcf_positive"],
                    pct_below_52w_high=(
                        round(((price_num - high52) / high52) * 100.0, 2)
                        if (price_num and high52 and high52 > 0)
                        else None
                    ),
                    above_sma200=(price_num > sma200 if (price_num and sma200 and sma200 > 0) else None),
                    ev_to_gross_profit=base_fund["ev_to_gross_profit"],
                )
                pre_ev = evaluate_buy_opportunity(pre_metrics)
                if not pre_ev.red_flags or pre_ev.score >= WATCH_SCORE_THRESHOLD:
                    base_fund = _compute_fundamentals_from_info(info, ticker, fetch_statements=True)

            base_fund["name"] = info.get("shortName") or info.get("longName") or symbol
            base_fund["updated_at"] = datetime.now(timezone.utc).isoformat()
            base_fund["ttl_hours"] = round(random.uniform(20.0, 28.0), 2)
            return base_fund
        except Exception as e:
            last_err = e
            if attempt == 0:
                time.sleep(0.8 + random.uniform(0.1, 0.5))

    if last_err is not None:
        print(f"⚠️  Tunnuslukuhaku epäonnistui ({symbol}): {last_err}")
    return None


def build_metrics_from_cache_and_price(
    stock: dict,
    price_info: Optional[dict],
    fund_entry: Optional[dict],
) -> Optional[StockMetrics]:
    """Yhdistää live-hinnan ja välimuistin tunnusluvut dynaamisesti StockMetrics-olioksi."""
    if not price_info:
        return None
    live_price = _safe_float(price_info.get("price"))
    if live_price is None or live_price <= 0:
        return None
    live_chg = _safe_float(price_info.get("change_pct")) or 0.0

    entry = fund_entry if isinstance(fund_entry, dict) else {}
    sym = stock.get("symbol", "").strip().upper()
    name = stock.get("name") or entry.get("name") or sym

    high52 = _safe_float(entry.get("fifty_two_high"))
    pct_below_52w_high = (
        round(((live_price - high52) / high52) * 100.0, 2)
        if (high52 is not None and high52 > 0)
        else None
    )

    sma200 = _safe_float(entry.get("sma200"))
    above_sma200 = (live_price > sma200) if (sma200 is not None and sma200 > 0) else None

    trailing_eps = _safe_float(entry.get("trailing_eps"))
    pe_current = (
        round(live_price / trailing_eps, 2)
        if (trailing_eps is not None and trailing_eps > 0)
        else _safe_float(entry.get("trailing_pe"))
    )

    forward_eps = _safe_float(entry.get("forward_eps"))
    pe_forward = (
        round(live_price / forward_eps, 2)
        if (forward_eps is not None and forward_eps > 0)
        else _safe_float(entry.get("forward_pe"))
    )

    trading_currency = str(entry.get("currency") or "").upper()
    financial_currency = str(entry.get("financial_currency") or "").upper()
    same_currency = not trading_currency or not financial_currency or trading_currency == financial_currency

    ev_to_gross_profit = None
    if same_currency:
        shares = _safe_float(entry.get("shares_outstanding"))
        live_mcap = (
            live_price * shares
            if (shares is not None and shares > 0)
            else _safe_float(entry.get("market_cap"))
        )
        ev_to_gross_profit = compute_ev_to_gross_profit(
            live_mcap,
            entry.get("total_debt"),
            entry.get("total_cash"),
            entry.get("gross_profit"),
        )
        if ev_to_gross_profit is None:
            ev_to_gross_profit = _safe_float(entry.get("ev_to_gross_profit"))

    return StockMetrics(
        ticker=sym,
        name=name,
        price=live_price,
        change_pct=live_chg,
        pe_current=pe_current,
        pe_forward=pe_forward,
        pe_hist_avg=_safe_float(entry.get("pe_hist_avg")),
        roe_pct=_safe_float(entry.get("roe_pct")),
        net_debt_to_ebitda=_safe_float(entry.get("net_debt_to_ebitda")),
        fcf_positive=entry.get("fcf_positive"),
        pct_below_52w_high=pct_below_52w_high,
        above_sma200=above_sma200,
        roic_pct=_safe_float(entry.get("roic_pct")),
        ev_to_gross_profit=ev_to_gross_profit,
        currency=entry.get("currency"),
        market_cap=_safe_float(entry.get("market_cap")),
        target_price=_safe_float(entry.get("target_price")),
        recommendation=entry.get("recommendation"),
        dividend_yield=_safe_float(entry.get("dividend_yield")),
        sector=entry.get("sector"),
        fifty_two_high=high52,
        fifty_two_low=_safe_float(entry.get("fifty_two_low")),
        sma200=sma200,
        industry=entry.get("industry"),
        next_earnings_date=entry.get("next_earnings_date"),
        revenue_growth_pct=_safe_float(entry.get("revenue_growth_pct")),
        earnings_growth_pct=_safe_float(entry.get("earnings_growth_pct")),
    )


def fetch_universe_metrics(
    watchlist: Optional[list[dict]] = None,
    extra_tickers: Optional[Iterable[str]] = None,
    cache_path: Optional[Path] = None,
    max_refresh: int = DEFAULT_MAX_REFRESH_PER_RUN,
    include_extended: bool = False,
    priority_symbols: Optional[Iterable[str]] = None,
    max_workers: int = 4,
) -> list[StockMetrics]:
    """
    Hakee laajan universumin kurssit massahaulla ja päivittää vanhentuneet/puuttuvat
    tunnusluvut porrastetusti välimuistiin (fundamentals_cache.json).
    """
    items = list(watchlist) if watchlist is not None else get_active_watchlist()
    if extra_tickers:
        existing = {item["symbol"].strip().upper() for item in items}
        for sym in filter_watchlist(extra_tickers):
            if sym not in existing:
                items.append({"symbol": sym, "name": sym, "exchange": "Custom"})
                existing.add(sym)

    symbols = [item["symbol"].strip().upper() for item in items]
    priority_set = {
        s.strip().upper()
        for s in (priority_symbols if priority_symbols is not None else (d["symbol"] for d in DEFAULT_STOCKS))
    }

    t0 = time.time()
    prices = fetch_bulk_prices(symbols, include_extended=include_extended)
    price_elapsed = time.time() - t0

    cache_target = cache_path if cache_path is not None else FUNDAMENTALS_CACHE_FILE
    cache = load_fundamentals_cache(cache_target)
    now_utc = datetime.now(timezone.utc)

    # Prioriteettijärjestys: 1) omat osakkeet (vanhentuneet/puuttuvat), 2) puuttuvat, 3) vanhimmat vanhentuneet
    priority_stale: list[str] = []
    missing_syms: list[str] = []
    stale_syms: list[tuple[str, str]] = []
    for sym in symbols:
        entry = cache.get(sym)
        if is_cache_entry_fresh(entry, now_utc):
            continue
        if sym in priority_set:
            priority_stale.append(sym)
        elif not isinstance(entry, dict) or not entry.get("updated_at"):
            missing_syms.append(sym)
        else:
            stale_syms.append((str(entry.get("updated_at")), sym))
    stale_syms.sort(key=lambda pair: pair[0])

    candidates = priority_stale + missing_syms + [sym for _, sym in stale_syms]
    if max_refresh and max_refresh > 0:
        to_refresh = candidates[:max_refresh]
    else:
        to_refresh = candidates

    refreshed_ok = 0
    if to_refresh:
        workers = max(1, min(int(max_workers), len(to_refresh)))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {
                pool.submit(_extract_fundamental_snapshot, sym, True, sym in priority_set): sym
                for sym in to_refresh
            }
            for fut in as_completed(futures):
                sym = futures[fut]
                try:
                    snap = fut.result()
                    if snap:
                        cache[sym] = snap
                        refreshed_ok += 1
                except Exception:
                    pass
        save_fundamentals_cache(cache, cache_target)

    metrics_list: list[StockMetrics] = []
    for stock in items:
        sym = stock["symbol"].strip().upper()
        m = build_metrics_from_cache_and_price(stock, prices.get(sym), cache.get(sym))
        if m is not None:
            metrics_list.append(m)

    total_elapsed = time.time() - t0
    print(
        f"📦 Universumihaku valmis {total_elapsed:.1f}s (hinnat {price_elapsed:.1f}s) — "
        f"hintoja {len(prices)}/{len(symbols)}, välimuisti päivitetty {refreshed_ok}/{len(to_refresh)} "
        f"(jonossa {max(0, len(candidates) - len(to_refresh))}), arvioitavia {len(metrics_list)}."
    )
    return metrics_list


def parse_universe_arg(universe_arg: str) -> tuple[bool, tuple[str, ...]]:
    """Jäsentää --universe-parametrin (all, default, aliakset kuten asia/us tai indeksinimet)."""
    raw = (universe_arg or "all").strip().lower()
    if raw == "all":
        return True, DEFAULT_INDICES
    if raw == "default":
        return False, ()
    selected: list[str] = []
    seen: set[str] = set()
    for token in raw.split(","):
        key = token.strip()
        if not key:
            continue
        expanded = INDEX_ALIASES.get(key, (key,) if key in INDEX_CATALOG else ())
        for idx_key in expanded:
            if idx_key not in seen:
                seen.add(idx_key)
                selected.append(idx_key)
    return bool(selected), tuple(selected)


def get_active_watchlist(
    stocks=None,
    include_opportunities: bool = True,
    indices: Optional[Iterable[str]] = None,
) -> list[dict]:
    """Palauttaa suodatetun ja deduplikoitujen seurantaosakkeiden listan."""
    base_items = list(stocks) if stocks is not None else list(DEFAULT_STOCKS)
    if include_opportunities:
        selected_indices = tuple(indices) if indices is not None else DEFAULT_INDICES
        combined = get_full_universe(base_items, OPPORTUNITY_STOCKS, indices=selected_indices)
    else:
        combined = list(base_items)

    by_symbol: dict[str, dict] = {}
    ordered_raw: list[str] = []
    for entry in combined:
        sym = entry["symbol"].strip().upper()
        if sym not in by_symbol:
            by_symbol[sym] = entry
            ordered_raw.append(sym)

    return [by_symbol[sym] for sym in filter_watchlist(ordered_raw)]


def fetch_watchlist_metrics(
    watchlist: Optional[list[dict]] = None,
    extra_tickers: Optional[Iterable[str]] = None,
) -> list[StockMetrics]:
    """Hakee tuoreen osakedatan ja luo StockMetrics-oliot run_automatic_bot()-funktiolle."""
    items = list(watchlist) if watchlist is not None else get_active_watchlist()
    if extra_tickers:
        existing = {item["symbol"].strip().upper() for item in items}
        for sym in filter_watchlist(extra_tickers):
            if sym not in existing:
                items.append({"symbol": sym, "name": sym, "exchange": "Custom"})
                existing.add(sym)

    metrics_list: list[StockMetrics] = []
    for stock in items:
        try:
            data = fetch_stock_data(stock["symbol"])
            if data.get("price") is None:
                continue
            metrics_list.append(stock_to_metrics(data, stock))
        except Exception as e:
            print(f"⚠️  Virhe haettaessa osaketta {stock['symbol']}: {e}")
    return metrics_list


def _send_ntfy(title, body, topic="hugo-pinta-markets", tags="chart_with_upwards_trend,bar_chart", priority="high"):
    """Sisäinen apufunktio ntfy-viestin lähettämiseen yhtenäisen send_ntfy_message-funktion kautta."""
    tag_list = [t.strip() for t in tags.split(",") if t.strip()] if isinstance(tags, str) else tags
    try:
        send_ntfy_message(
            topic_url=f"https://ntfy.sh/{topic}",
            title=title,
            body=body,
            priority=priority,
            tags=tag_list,
        )
        print(f"📲 Ilmoitus lähetetty puhelimeen (ntfy: {topic})!")
    except Exception as e:
        print(f"⚠️  Virhe ilmoituksen lähetyksessä: {e}")


def format_morning_message(stock_items, opportunities=None, now=None) -> tuple[str, str]:
    """Rakentaa aamun ntfy-viestin otsikon ja rungon."""
    dt = now or datetime.now()
    weekday_fi = WEEKDAYS_FI.get(dt.weekday(), "Arkipäivä")
    title_str = f"📊 Osakeaamu: {weekday_fi}"

    lines = ["💼 Omat osakkeet:"]
    owned_symbols = set()
    for item, static in stock_items:
        sym = static.get("symbol", item.get("symbol", "")).strip().upper()
        if sym in EXCLUDED_TICKERS:
            continue
        owned_symbols.add(sym)
        ev = evaluate_buy_opportunity(stock_to_metrics(item, static))
        lines.append(_format_ntfy_stock_line(item, static, ev))

    if opportunities is None:
        opportunities = screen_opportunities(exclude_symbols=owned_symbols | EXCLUDED_TICKERS)
    lines.extend(_format_ntfy_opportunities(opportunities))

    return title_str, "\n".join(lines)


def format_evening_message(stock_items, opportunities=None, news_fetcher=fetch_stock_news, now=None) -> tuple[str, str]:
    """Rakentaa illan ntfy-viestin otsikon ja rungon."""
    dt = now or datetime.now()
    weekday_fi = WEEKDAYS_FI.get(dt.weekday(), "Arkipäivä")
    title_str = f"📊 Osakeilta: {weekday_fi}"

    lines = ["💼 Omat osakkeet (Päivän päätös):"]
    owned_symbols = set()
    for item, static in stock_items:
        sym = static.get("symbol", item.get("symbol", "")).strip().upper()
        if sym in EXCLUDED_TICKERS:
            continue
        owned_symbols.add(sym)
        ev = evaluate_buy_opportunity(stock_to_metrics(item, static))
        lines.append(_format_ntfy_stock_line(item, static, ev))

    big_movers = [
        i for i, s in stock_items
        if s.get("symbol", i.get("symbol", "")).strip().upper() not in EXCLUDED_TICKERS
        and abs(i.get("change_pct") or 0) >= 2.0
    ]
    if big_movers and news_fetcher is not None:
        news_items = []
        for item in big_movers[:2]:
            headlines = news_fetcher(item["symbol"], max_items=1)
            if headlines:
                s_name = item["name"].split(" ")[0]
                news_items.append(f"• {s_name}: {headlines[0][:75]}")
        if news_items:
            lines.append("")
            lines.append("🗞️ Päivän uutispoiminnot:")
            lines.extend(news_items)

    if opportunities is None:
        opportunities = screen_opportunities(exclude_symbols=owned_symbols | EXCLUDED_TICKERS)
    lines.extend(_format_ntfy_opportunities(opportunities))

    return title_str, "\n".join(lines)


def send_morning_notification(stock_items, topic="hugo-pinta-markets"):
    """
    🌅 AAMULÄHETYS (klo 08:55) — Pörssi aukeaa 5 minuutin päästä!
    Lähettää siistin katsauksen jokaisesta osakkeesta kerran sekä mahdolliset OSTA-kohteet.
    """
    title_str, body_str = format_morning_message(stock_items)
    _send_ntfy(
        title=title_str,
        body=body_str,
        topic=topic,
        tags="chart_with_upwards_trend,bell",
        priority="high"
    )


def send_evening_notification(stock_items, topic="hugo-pinta-markets"):
    """
    🌆 ILTAKATSAUS (klo 17:35) — Päivän yhteenveto.
    Selkeä rakenne ilman osakkeiden toistamista useaan kertaan.
    """
    title_str, body_str = format_evening_message(stock_items)
    _send_ntfy(
        title=title_str,
        body=body_str,
        topic=topic,
        tags="bar_chart,bell",
        priority="default"
    )


def send_ntfy_notification(stock_items, topic="hugo-pinta-markets"):
    """Perus push-ilmoitus (yhteensopivuus vanhaan --notify flagiin)."""
    send_morning_notification(stock_items, topic=topic)


def main():
    parser = argparse.ArgumentParser(description="Hugo Pinta Markkinadata & Osakeseuranta")
    parser.add_argument("--detail", "-d", type=str, help="Näytä syväanalyysi tietylle osakesymbolille (esim. NVDA tai NESTE.HE)")
    parser.add_argument("--export", "-e", action="store_true", help="Vie markkinakatsaus Markdown-tiedostoon (markkinakatsaus.md)")
    parser.add_argument("--notify", "-n", action="store_true", help="Lähetä perus push-ilmoitus puhelimeen (ntfy.sh)")
    parser.add_argument("--morning", action="store_true", help="🌅 Lähetä aamulähetys — pörssi aukeaa 5min päästä")
    parser.add_argument("--evening", action="store_true", help="🌆 Lähetä iltakatsaus — päivän yhteenveto, voittajat & häviäjät, uutiset")
    parser.add_argument("--auto", action="store_true", help="🤖 Aja automaattinen Nordnet-sijoitusbotti (OMXH25 + Nasdaq 100 + S&P 500)")
    parser.add_argument("--evening-digest", action="store_true", help="Pakota iltapörssikatsauksen lähetys automaattibotilla")
    parser.add_argument("--universe", type=str, default="nordnet", help="Seurantauniversumi --auto-ajolle: nordnet (oletus), all, default, asia, us tai indeksilista")
    parser.add_argument("--allow-non-nordnet", action="store_true", help="Salli hälytykset myös osakkeista, joita ei voi ostaa suoraan Nordnet Suomesta")
    parser.add_argument("--buy-cooldown-days", type=int, default=BUY_ALERT_COOLDOWN_DAYS, help="Ostohälytyksen cooldown päivinä per yhtiö (oletus 30)")
    parser.add_argument("--max-daily-alerts", type=int, default=MAX_DAILY_BUY_ALERTS, help="Uusien ostohälytysten enimmäismäärä per päivä (oletus 3)")
    parser.add_argument("--max-refresh", type=int, default=DEFAULT_MAX_REFRESH_PER_RUN, help="Välimuistista päivitettävien osakkeiden enimmäismäärä per ajo (0 = kaikki)")
    parser.add_argument("--topic-url", type=str, default=os.environ.get("NTFY_TOPIC_URL", DEFAULT_NTFY_TOPIC_URL), help="ntfy.sh topic-URL")
    parser.add_argument("--token", type=str, default=os.environ.get("NTFY_TOKEN"), help="Valinnainen ntfy Bearer-token")
    parser.add_argument("--no-publish-reports", action="store_true", help="Generoi raportit paikallisesti mutta älä commitoi/puske niitä Git-repoon")
    parser.add_argument("--add", "-a", type=str, help="Lisää uusi symboli tilapäisesti mukaan seurantaan")
    parser.add_argument("--signals", "-s", action="store_true", help="Näytä yksityiskohtainen sijoitussignaalianalyysi (aliarvostus & ostohetki)")
    args = parser.parse_args()

    # Tarkistetaan asennetut paketit
    try:
        import yfinance
        import rich
    except ImportError:
        print("⚠️  Puuttuvia paketteja. Aja komento `uv add yfinance rich` tai suorita ohjelma komennolla:")
        print("   uv run tracker.py")
        sys.exit(1)

    if args.detail:
        print_detail_view(args.detail)
        return

    if args.auto or args.evening_digest:
        include_indices, selected_indices = parse_universe_arg(args.universe)
        watchlist = get_active_watchlist(
            include_opportunities=include_indices,
            indices=selected_indices if include_indices else (),
        )
        _, _, thin_liquidity = get_us_session_info()
        stocks = fetch_universe_metrics(
            watchlist=watchlist,
            extra_tickers=[args.add] if args.add else None,
            max_refresh=args.max_refresh,
            include_extended=thin_liquidity,
        )

        def _confirm_live(symbol: str) -> Optional[StockMetrics]:
            try:
                data = fetch_stock_data(symbol)
                if data.get("price") is None:
                    return None
                return stock_to_metrics(data)
            except Exception as e:
                print(f"⚠️  Live-varmennus epäonnistui ({symbol}): {e}")
                return None

        ctx_provider = MarketContextProvider()
        nordnet_mode = not args.allow_non_nordnet
        run_automatic_bot(
            topic_url=args.topic_url,
            stocks=stocks,
            force_evening_digest=args.evening_digest,
            token=args.token,
            confirm_stock_fn=_confirm_live,
            reports_dir=REPORTS_DIR,
            publish_reports_fn=(None if args.no_publish_reports else publish_reports_to_git),
            paper_trades_path=PAPER_TRADES_FILE,
            market_context_fn=lambda sm: ctx_provider.get_context_for_stock(
                sm.ticker, sector=sm.sector, industry=sm.industry
            ),
            spy_price_fn=ctx_provider.get_spy_price,
            nordnet_only=nordnet_mode,
            buy_cooldown_days=args.buy_cooldown_days,
            max_daily_buy_alerts=(args.max_daily_alerts if args.max_daily_alerts > 0 else None),
            exit_warning_cooldown_days=EXIT_WARNING_COOLDOWN_DAYS,
            skip_sell_consensus=True,
            use_sticky_evening_digest=True,
            nordnet_hours_only=nordnet_mode,
            news_fetcher_fn=fetch_stock_news_items,
        )
        return

    stocks_to_track = get_active_watchlist(include_opportunities=False)
    if args.add and args.add.strip().upper() not in EXCLUDED_TICKERS:
        stocks_to_track.append({"symbol": args.add.strip().upper(), "name": args.add, "exchange": "Custom"})

    print("Haetaan tuoreimmat kurssit ja kertoimet markkinoilta...")
    results = []
    for stock in stocks_to_track:
        data = fetch_stock_data(stock["symbol"])
        results.append((data, stock))

    print_rich_table(results)

    if args.signals:
        print_signals_view(results)

    if args.morning:
        send_morning_notification(results)
    elif args.evening:
        send_evening_notification(results)
    elif args.notify:
        send_ntfy_notification(results)

    if args.export:
        export_markdown_report(results)

if __name__ == "__main__":
    main()
