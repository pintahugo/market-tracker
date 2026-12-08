#!/usr/bin/env python3
"""
Hugo Pinta - Markkinadata & Osakeseuranta
Seuraa valittuja osakkeita ja tulostaa reaaliaikaiset kurssit,
valuaatiokertoimet sekä sijoitussignaalit (aliarvostusanalyysi).
"""

import sys
import math
import argparse
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

BUY_SCORE_THRESHOLD = 90
WATCH_SCORE_THRESHOLD = 70
MIN_COVERAGE_FOR_BUY = 75.0  # Vähintään 75 % mittareista saatavilla OSTA-signaaliin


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
    pct_below_52w_high: Optional[float] = None
    above_sma200: Optional[bool] = None


@dataclass
class BuyEvaluation:
    signal: str
    score: int
    data_coverage_pct: float
    reasons: list[str]
    red_flags: list[str]
    missing_fields: list[str]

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
    # yfinance voi antaa osingon joko desimaalina (0.045) tai prosenttina (4.5)
    pct = val * 100 if val < 0.3 else val
    return f"{pct:.2f} %"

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


def evaluate_buy_opportunity(m: StockMetrics) -> BuyEvaluation:
    """
    Pisteyttää osakkeen ostopotentiaalin 0–100 saatavilla oleviin mittareihin skaalattuna.
    Laskee datakattavuuden (data_coverage_pct) ja vaatii OSTA-signaaliin
    vähintään 75 % kattavuuden sekä >= 90 pistettä ilman punaisia lippuja.
    """
    earned_points = 0.0
    max_possible_points = 0.0
    total_possible_max = 100.0

    reasons: list[str] = []
    red_flags: list[str] = []
    missing: list[str] = []

    # 1. Tuleva P/E (max 15 p)
    w = 15.0
    if m.pe_forward is not None and m.pe_forward > 0:
        max_possible_points += w
        if m.pe_forward <= 14:
            earned_points += 15.0
            reasons.append(f"Tuleva P/E {m.pe_forward:.1f}")
        elif m.pe_forward <= 20:
            earned_points += 8.0
            reasons.append(f"Kohtuullinen tuleva P/E {m.pe_forward:.1f}")
        else:
            red_flags.append(f"Korkea tuleva P/E {m.pe_forward:.1f}")
    else:
        missing.append("Tuleva P/E")

    # 2. Nykyinen P/E vs. historiallinen keskiarvo (max 15 p)
    w = 15.0
    if (
        m.pe_current is not None
        and m.pe_hist_avg is not None
        and m.pe_current > 0
        and m.pe_hist_avg > 0
    ):
        max_possible_points += w
        ratio = m.pe_current / m.pe_hist_avg
        if ratio <= 0.80:
            earned_points += 15.0
            reasons.append(f"P/E {m.pe_current:.1f} vs. hist. ka {m.pe_hist_avg:.1f}")
        elif ratio <= 0.92:
            earned_points += 8.0
            reasons.append(f"Alle hist. P/E:n ({m.pe_hist_avg:.1f})")
        elif ratio >= 1.25:
            red_flags.append(f"Kallis vs. historia ({m.pe_current:.1f} vs. {m.pe_hist_avg:.1f})")
    else:
        missing.append("Hist. P/E-vertailu")

    # 3. ROE (max 18 p)
    w = 18.0
    if m.roe_pct is not None:
        max_possible_points += w
        if m.roe_pct >= 18:
            earned_points += 18.0
            reasons.append(f"Vahva ROE {m.roe_pct:.1f} %")
        elif m.roe_pct >= 12:
            earned_points += 10.0
            reasons.append(f"Hyvä ROE {m.roe_pct:.1f} %")
        else:
            red_flags.append(f"Heikko ROE {m.roe_pct:.1f} %")
    else:
        missing.append("ROE")

    # 4. Vapaa kassavirta (max 17 p)
    w = 17.0
    if m.fcf_positive is not None:
        max_possible_points += w
        if m.fcf_positive:
            earned_points += 17.0
            reasons.append("Positiivinen FCF")
        else:
            red_flags.append("Negatiivinen FCF")
    else:
        missing.append("Vapaa kassavirta")

    # 5. Velkaantuneisuus Net Debt / EBITDA (max 15 p)
    w = 15.0
    if m.net_debt_to_ebitda is not None:
        max_possible_points += w
        if m.net_debt_to_ebitda <= 1.5:
            earned_points += 15.0
            reasons.append(f"Net Debt/EBITDA {m.net_debt_to_ebitda:.1f}x")
        elif m.net_debt_to_ebitda <= 3.0:
            earned_points += 7.0
        else:
            red_flags.append(f"Korkea velka ({m.net_debt_to_ebitda:.1f}x)")
    else:
        missing.append("Velka/EBITDA")

    # 6. SMA200-trendi (max 10 p)
    w = 10.0
    if m.above_sma200 is not None:
        max_possible_points += w
        if m.above_sma200:
            earned_points += 10.0
            reasons.append("Yli SMA200")
        else:
            red_flags.append("Alle SMA200")
    else:
        missing.append("SMA200")

    # 7. Etäisyys 52v huipusta (max 10 p)
    w = 10.0
    if m.pct_below_52w_high is not None:
        max_possible_points += w
        if -30.0 <= m.pct_below_52w_high <= -8.0 and m.above_sma200 is not False:
            earned_points += 10.0
            reasons.append(f"{abs(m.pct_below_52w_high):.1f} % 52v huipusta")
        elif m.pct_below_52w_high < -45.0:
            red_flags.append(f"Syvä lasku ({m.pct_below_52w_high:.1f} % 52v huipusta)")
    else:
        missing.append("52v huippu")

    data_coverage_pct = round((max_possible_points / total_possible_max) * 100.0, 1)
    if max_possible_points > 0:
        score = int(round((earned_points / max_possible_points) * 100.0))
    else:
        score = 0

    score = max(0, min(100, score))
    severe_debt = m.net_debt_to_ebitda is not None and m.net_debt_to_ebitda > 3.5
    negative_fcf = m.fcf_positive is False
    enough_data = data_coverage_pct >= MIN_COVERAGE_FOR_BUY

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
        data_coverage_pct=data_coverage_pct,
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

def fetch_stock_data(symbol):
    import yfinance as yf
    ticker = yf.Ticker(symbol)
    
    # Haetaan tiedot
    info = {}
    try:
        info = ticker.info or {}
    except Exception:
        info = {}

    # Hinta ja muutos
    price = info.get("currentPrice") or info.get("regularMarketPrice")
    prev_close = info.get("regularMarketPreviousClose") or info.get("previousClose")
    currency = info.get("currency", "EUR")

    # Jos info ei antanut hintaa, haetaan tuoreimmasta historiasta
    if price is None:
        try:
            hist = ticker.history(period="2d")
            if not hist.empty:
                price = float(hist["Close"].iloc[-1])
                if len(hist) > 1:
                    prev_close = float(hist["Close"].iloc[-2])
        except Exception:
            pass

    # Lasketaan päivän muutos
    change = None
    change_pct = None
    price_num = _safe_float(price)
    prev_num = _safe_float(prev_close)
    if price_num is not None and prev_num is not None and prev_num > 0:
        change = price_num - prev_num
        change_pct = (change / prev_num) * 100

    # Lasketaan lisämittarit StockMetrics / evaluate_buy_opportunity -arviointia varten
    roe_raw = _safe_float(info.get("returnOnEquity"))
    roe_pct = round(roe_raw * 100.0, 2) if roe_raw is not None else None

    total_debt = _safe_float(info.get("totalDebt"))
    total_cash = _safe_float(info.get("totalCash"))
    ebitda = _safe_float(info.get("ebitda"))
    net_debt_to_ebitda = None
    if total_debt is not None and total_cash is not None and ebitda is not None and ebitda > 0:
        net_debt_to_ebitda = round((total_debt - total_cash) / ebitda, 2)

    fcf = _safe_float(info.get("freeCashflow"))
    fcf_positive = (fcf > 0) if fcf is not None else None

    high52 = _safe_float(info.get("fiftyTwoWeekHigh"))
    pct_below_52w_high = None
    if price_num is not None and price_num > 0 and high52 is not None and high52 > 0:
        pct_below_52w_high = round(((price_num - high52) / high52) * 100.0, 2)
    else:
        hi_chg = _safe_float(info.get("fiftyTwoWeekHighChangePercent"))
        if hi_chg is not None:
            pct_below_52w_high = round(hi_chg * 100.0, 2)

    sma200 = _safe_float(info.get("twoHundredDayAverage"))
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
        "currency": currency,
        "price": price_num,
        "prev_close": prev_num,
        "change": change,
        "change_pct": change_pct,
        "trailing_pe": _safe_float(info.get("trailingPE")),
        "forward_pe": _safe_float(info.get("forwardPE")),
        "pe_hist_avg": _safe_float(info.get("pe_hist_avg")),
        "roe_pct": roe_pct,
        "net_debt_to_ebitda": net_debt_to_ebitda,
        "fcf_positive": fcf_positive,
        "pct_below_52w_high": pct_below_52w_high,
        "above_sma200": above_sma200,
        "sma200": sma200,
        "market_cap": info.get("marketCap"),
        "dividend_yield": info.get("dividendYield"),
        "fifty_two_low": _safe_float(info.get("fiftyTwoWeekLow")),
        "fifty_two_high": high52,
        "target_price": _safe_float(info.get("targetMeanPrice")),
        "recommendation": info.get("recommendationKey"),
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
• P/E (toteutunut TTM): {format_pe(data['trailing_pe'])}
• Forward P/E (ennustettu): {format_pe(data['forward_pe'])}
• ROE: {roe_str}  |  Net Debt / EBITDA: {nd_str}  |  FCF: {fcf_str}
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


def fetch_stock_news(symbol, max_items=2):
    """Hakee viimeisimmät uutisotsikot yfinancesta tietylle osakkeelle."""
    try:
        import yfinance as yf
        ticker = yf.Ticker(symbol)
        news = ticker.news or []
        headlines = []
        for article in news[:max_items]:
            content = article.get("content", {})
            title = content.get("title") or article.get("title", "")
            if title:
                headlines.append(title)
        return headlines
    except Exception:
        return []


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


def _send_ntfy(title, body, topic="hugo-pinta-markets", tags="chart_with_upwards_trend,bar_chart", priority="high"):
    """Sisäinen apufunktio ntfy-viestin lähettämiseen."""
    import urllib.request
    url = f"https://ntfy.sh/{topic}"
    req = urllib.request.Request(
        url,
        data=body.encode("utf-8"),
        headers={
            "Title": title.encode("utf-8"),
            "Priority": priority,
            "Tags": tags,
        },
        method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            if resp.status == 200:
                print(f"📲 Ilmoitus lähetetty puhelimeen (ntfy: {topic})!")
            else:
                print(f"⚠️  ntfy vastasi tilakoodilla {resp.status}")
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
        owned_symbols.add(static.get("symbol", item.get("symbol", "")))
        ev = evaluate_buy_opportunity(stock_to_metrics(item, static))
        lines.append(_format_ntfy_stock_line(item, static, ev))

    if opportunities is None:
        opportunities = screen_opportunities(exclude_symbols=owned_symbols)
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
        owned_symbols.add(static.get("symbol", item.get("symbol", "")))
        ev = evaluate_buy_opportunity(stock_to_metrics(item, static))
        lines.append(_format_ntfy_stock_line(item, static, ev))

    big_movers = [i for i, _ in stock_items if abs(i.get("change_pct") or 0) >= 2.0]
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
        opportunities = screen_opportunities(exclude_symbols=owned_symbols)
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

    stocks_to_track = list(DEFAULT_STOCKS)
    if args.add:
        stocks_to_track.append({"symbol": args.add, "name": args.add, "exchange": "Custom"})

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
