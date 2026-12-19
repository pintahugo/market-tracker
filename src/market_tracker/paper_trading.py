"""
Automaattinen paper trading -seuranta, 7/30/90 pv välietappituotot,
yhteenvetoraportti (reports/paper-trading.md) sekä exit-varoituslogiikka.
"""

from datetime import date, datetime
import json
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo


LOCAL_TZ = ZoneInfo("Europe/Helsinki")
PAPER_TRADES_FILE = Path("data/paper_trades.json")
PAPER_TRADING_REPORT_FILENAME = "paper-trading.md"
EXIT_SCORE_THRESHOLD = 65
EXIT_DRAWDOWN_PCT = -15.0
EXIT_WARNING_HISTORY_PREFIX = "__EXIT_WARNING__:"
MILESTONE_DAYS: tuple[tuple[str, int], ...] = (("7d", 7), ("30d", 30), ("90d", 90))


def _local_now(now_local: Optional[datetime] = None) -> datetime:
    return (now_local or datetime.now(LOCAL_TZ)).astimezone(LOCAL_TZ)


def exit_warning_history_key(ticker: str) -> str:
    return f"{EXIT_WARNING_HISTORY_PREFIX}{(ticker or '').strip().upper()}"


def load_paper_trades(path: Path = PAPER_TRADES_FILE) -> dict:
    """Lataa pysyvän data/paper_trades.json -tiedoston tai palauttaa tyhjän rakenteen."""
    if not path.exists():
        return {"updated_at": None, "trades": []}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("trades"), list):
            return data
    except (json.JSONDecodeError, OSError):
        pass
    return {"updated_at": None, "trades": []}


def save_paper_trades(store: dict, path: Path = PAPER_TRADES_FILE) -> None:
    """Tallentaa paper_trades.json-tiedoston luoden tarvittaessa data/-hakemiston."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(store, indent=2, ensure_ascii=False), encoding="utf-8")


def _calc_return_pct(entry: Optional[float], current: Optional[float]) -> Optional[float]:
    if entry is None or current is None or entry <= 0:
        return None
    return round(((current - entry) / entry) * 100.0, 2)


def record_paper_trade(
    store: dict,
    ticker: str,
    name: str,
    score: int,
    entry_price: float,
    spy_entry_price: Optional[float] = None,
    report_filename: Optional[str] = None,
    report_url: Optional[str] = None,
    currency: Optional[str] = None,
    now_local: Optional[datetime] = None,
) -> tuple[dict, bool]:
    """
    Kirjaa uuden >= 90/100 ostohälytyksen paper_trades-rakenteeseen.
    Saman päivän ja saman tickerin duplikaattia ei lisätä kahdesti.
    """
    now_dt = _local_now(now_local)
    date_str = now_dt.strftime("%Y-%m-%d")
    sym = (ticker or "").strip().upper()
    trades = store.setdefault("trades", [])

    for existing in trades:
        if existing.get("date") == date_str and str(existing.get("ticker", "")).upper() == sym:
            if report_filename and not existing.get("report_filename"):
                existing["report_filename"] = report_filename
            if report_url:
                existing["report_url"] = report_url
            return existing, False

    has_spy = spy_entry_price is not None and spy_entry_price > 0
    trade = {
        "id": f"{date_str}-{sym}",
        "date": date_str,
        "ticker": sym,
        "name": name or sym,
        "currency": currency or "USD",
        "score": int(score),
        "entry_price": round(float(entry_price), 4),
        "spy_entry_price": round(float(spy_entry_price), 4) if has_spy else None,
        "status": "active",
        "report_filename": report_filename,
        "report_url": report_url,
        "current_price": round(float(entry_price), 4),
        "current_spy_price": round(float(spy_entry_price), 4) if has_spy else None,
        "return_pct": 0.0,
        "spy_return_pct": 0.0 if has_spy else None,
        "alpha_pct": 0.0 if has_spy else None,
        "last_updated_date": date_str,
        "milestones": {"7d": None, "30d": None, "90d": None},
        "warnings": [],
    }
    trades.append(trade)
    store["updated_at"] = now_dt.isoformat()
    return trade, True


def update_single_trade_metrics(
    trade: dict,
    current_price: Optional[float],
    spy_price: Optional[float],
    now_local: Optional[datetime] = None,
) -> bool:
    """Päivittää yksittäisen paper-kaupan hinnan, tuoton, SPY-ylituoton ja 7/30/90 pv välietapit."""
    if current_price is None or current_price <= 0:
        return False

    now_dt = _local_now(now_local)
    today_date = now_dt.date()
    today_str = now_dt.strftime("%Y-%m-%d")

    entry_price = trade.get("entry_price")
    spy_entry = trade.get("spy_entry_price")

    ret_pct = _calc_return_pct(entry_price, current_price)
    spy_ret_pct = _calc_return_pct(spy_entry, spy_price) if (spy_entry and spy_price) else trade.get("spy_return_pct")
    alpha_pct = round(ret_pct - spy_ret_pct, 2) if (ret_pct is not None and spy_ret_pct is not None) else None

    trade["current_price"] = round(float(current_price), 4)
    if spy_price is not None and spy_price > 0:
        trade["current_spy_price"] = round(float(spy_price), 4)
    trade["return_pct"] = ret_pct
    trade["spy_return_pct"] = spy_ret_pct
    trade["alpha_pct"] = alpha_pct
    trade["last_updated_date"] = today_str

    milestones = trade.setdefault("milestones", {"7d": None, "30d": None, "90d": None})
    try:
        entry_date = date.fromisoformat(str(trade.get("date", ""))[:10])
        days_elapsed = (today_date - entry_date).days
    except ValueError:
        days_elapsed = -1

    for key, min_days in MILESTONE_DAYS:
        if days_elapsed >= min_days and milestones.get(key) is None:
            milestones[key] = {
                "date": today_str,
                "price": round(float(current_price), 4),
                "return_pct": ret_pct,
                "spy_return_pct": spy_ret_pct,
                "alpha_pct": alpha_pct,
            }
    return True


def update_paper_trades(
    store: dict,
    price_map: dict[str, float],
    spy_price: Optional[float] = None,
    now_local: Optional[datetime] = None,
) -> int:
    """Päivittää sekä aktiiviset että päättyneet paper-kaupat tuoreilla hinnoilla ja välietapeilla."""
    now_dt = _local_now(now_local)
    norm_prices = {str(k).strip().upper(): float(v) for k, v in price_map.items() if v is not None and v > 0}
    updated = 0
    for trade in store.get("trades", []):
        sym = str(trade.get("ticker", "")).strip().upper()
        cur_price = norm_prices.get(sym)
        if cur_price is not None and update_single_trade_metrics(trade, cur_price, spy_price, now_dt):
            updated += 1
    store["updated_at"] = now_dt.isoformat()
    return updated


def compute_paper_trading_stats(trades: list[dict]) -> dict:
    """Laskee yhteenvetotunnusluvut (osumaprosentti, keskim. tuotto vs. S&P 500)."""
    total = len(trades)
    active_count = sum(1 for t in trades if t.get("status") == "active")
    closed_count = total - active_count

    returns = [float(t["return_pct"]) for t in trades if t.get("return_pct") is not None]
    spy_returns = [float(t["spy_return_pct"]) for t in trades if t.get("spy_return_pct") is not None]
    alphas = [float(t["alpha_pct"]) for t in trades if t.get("alpha_pct") is not None]

    hit_rate = round((sum(1 for r in returns if r > 0) / len(returns)) * 100.0, 1) if returns else None
    beat_spy = round((sum(1 for a in alphas if a > 0) / len(alphas)) * 100.0, 1) if alphas else None
    avg_ret = round(sum(returns) / len(returns), 2) if returns else None
    avg_spy = round(sum(spy_returns) / len(spy_returns), 2) if spy_returns else None
    avg_alpha = round(sum(alphas) / len(alphas), 2) if alphas else None

    return {
        "total": total,
        "active_count": active_count,
        "closed_count": closed_count,
        "hit_rate_pct": hit_rate,
        "beat_spy_pct": beat_spy,
        "avg_return_pct": avg_ret,
        "avg_spy_return_pct": avg_spy,
        "avg_alpha_pct": avg_alpha,
    }


def _fmt_pct(val: Optional[float]) -> str:
    return f"{val:+.2f} %" if val is not None else "—"


def _fmt_milestone(entry: Optional[dict]) -> str:
    if not isinstance(entry, dict) or entry.get("return_pct") is None:
        return "—"
    ret = f"{float(entry['return_pct']):+.1f} %"
    if entry.get("alpha_pct") is not None:
        return f"{ret} (vs. SPY {float(entry['alpha_pct']):+.1f} %)"
    return ret


def _format_trade_row(trade: dict) -> str:
    ticker = trade.get("ticker", "")
    rfile = trade.get("report_filename")
    rurl = trade.get("report_url")
    if rfile:
        ticker_cell = f"[{ticker}](./{rfile})"
    elif rurl:
        ticker_cell = f"[{ticker}]({rurl})"
    else:
        ticker_cell = ticker

    entry_p = trade.get("entry_price")
    cur_p = trade.get("current_price")
    entry_txt = f"{float(entry_p):.2f}" if entry_p is not None else "—"
    cur_txt = f"{float(cur_p):.2f}" if cur_p is not None else "—"

    milestones = trade.get("milestones") or {}
    warn_count = len(trade.get("warnings") or [])
    warn_txt = f"⚠️ {warn_count}" if warn_count else "—"

    return (
        f"| {trade.get('date', '—')} | {ticker_cell} | {trade.get('score', '—')} | "
        f"{entry_txt} | {cur_txt} | {_fmt_pct(trade.get('return_pct'))} | "
        f"{_fmt_pct(trade.get('alpha_pct'))} | {_fmt_milestone(milestones.get('7d'))} | "
        f"{_fmt_milestone(milestones.get('30d'))} | {_fmt_milestone(milestones.get('90d'))} | {warn_txt} |"
    )


def generate_paper_trading_summary_markdown(
    store: dict,
    now_local: Optional[datetime] = None,
) -> str:
    """Rakentaa selkeän reports/paper-trading.md -yhteenvetosivun."""
    now_dt = _local_now(now_local)
    trades = list(store.get("trades", []))
    stats = compute_paper_trading_stats(trades)

    def _stat_pct(val: Optional[float], signed: bool = False) -> str:
        if val is None:
            return "ei saatavilla"
        return f"{val:+.2f} %" if signed else f"{val:.1f} %"

    active_trades = [t for t in trades if t.get("status") == "active"]
    closed_trades = [t for t in trades if t.get("status") != "active"]
    active_trades.sort(key=lambda t: str(t.get("date", "")), reverse=True)
    closed_trades.sort(key=lambda t: str(t.get("date", "")), reverse=True)

    header = (
        "| Päivä | Ticker | Pisteet | Hälytyshinta | Nykyhinta | Tuotto | vs. SPY | 7 pv | 30 pv | 90 pv | Varoitukset |\n"
        "| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |"
    )

    lines = [
        "# 📈 Paper Trading -seuranta",
        "",
        f"**Päivitetty:** {now_dt.strftime('%d.%m.%Y klo %H:%M %Z')}  ",
        "Automaattinen seuranta kaikille ≥ 90/100 ostohälytyksille (vertailuindeksi: S&P 500 / `SPY`).",
        "",
        "## Yhteenveto",
        "",
        "| Mittari | Arvo |",
        "| :--- | :--- |",
        f"| Seurattuja hälytyksiä yhteensä | **{stats['total']}** |",
        f"| Avoimet (active) | **{stats['active_count']}** |",
        f"| Historialliset / päättyneet | **{stats['closed_count']}** |",
        f"| Osumaprosentti (tuotto > 0 %) | **{_stat_pct(stats['hit_rate_pct'])}** |",
        f"| Voittaa SPY:n (ylituotto > 0 %) | **{_stat_pct(stats['beat_spy_pct'])}** |",
        f"| Keskimääräinen tuotto | **{_stat_pct(stats['avg_return_pct'], signed=True)}** |",
        f"| SPY:n keskimääräinen tuotto | {_stat_pct(stats['avg_spy_return_pct'], signed=True)} |",
        f"| Keskimääräinen ylituotto vs. S&P 500 | **{_stat_pct(stats['avg_alpha_pct'], signed=True)}** |",
        "",
        "## Avoimet hälytykset (active)",
        "",
    ]

    if active_trades:
        lines.append(header)
        for t in active_trades:
            lines.append(_format_trade_row(t))
    else:
        lines.append("*Ei aktiivisia paper trading -positioita vielä.*")

    lines.extend([
        "",
        "## Historialliset / päättyneet hälytykset",
        "",
    ])
    if closed_trades:
        lines.append(header)
        for t in closed_trades:
            lines.append(_format_trade_row(t))
    else:
        lines.append("*Ei päättyneitä hälytyksiä vielä.*")

    lines.extend([
        "",
        "---",
        "*Tuotot lasketaan automaattisesti suhteessa hälytyspäivän hintaan ja `SPY`-vertailuhintaan. Ei sijoitusneuvonta.*",
        "",
    ])
    return "\n".join(lines)


def write_paper_trading_summary(
    store: dict,
    reports_dir: Path,
    now_local: Optional[datetime] = None,
) -> Path:
    reports_dir.mkdir(parents=True, exist_ok=True)
    target = reports_dir / PAPER_TRADING_REPORT_FILENAME
    target.write_text(generate_paper_trading_summary_markdown(store, now_local), encoding="utf-8")
    return target


def evaluate_exit_warning(trade: dict, m, ev) -> list[str]:
    """
    Tarkistaa aktiivisen (active) paper trading -osakkeen luopumis- ja varoitusehdot:
    1) pisteet < 65/100 (kun datakattavuus >= 50 %), TAI
    2) uusi vakava punainen lippu, TAI
    3) kurssi laskenut >= 15 % paper trading -hälytyshinnasta.
    """
    if trade.get("status") != "active":
        return []

    reasons: list[str] = []
    if ev.data_coverage_pct >= 50.0 and ev.score < EXIT_SCORE_THRESHOLD:
        reasons.append(f"Pisteet laskeneet alle {EXIT_SCORE_THRESHOLD}/100 ({ev.score}/100)")

    severe_flags: list[str] = []
    if m.fcf_positive is False:
        severe_flags.append("Uusi vakava punainen lippu: Negatiivinen vapaa kassavirta (FCF)")
    if m.net_debt_to_ebitda is not None and m.net_debt_to_ebitda > 3.5:
        severe_flags.append(
            f"Uusi vakava punainen lippu: Korkea velkaantuneisuus ({m.net_debt_to_ebitda:.1f}x Net Debt/EBITDA)"
        )
    if m.pct_below_52w_high is not None and m.pct_below_52w_high < -45.0:
        severe_flags.append(
            f"Uusi vakava punainen lippu: Syvä lasku 52v huipusta ({m.pct_below_52w_high:.1f} %)"
        )
    if m.above_sma200 is False:
        severe_flags.append("Uusi vakava punainen lippu: Kurssi laskenut alle SMA200-trendin")

    if severe_flags:
        reasons.extend(severe_flags)
    elif len(ev.red_flags) >= 2:
        reasons.append(f"Useita punaisia lippuja: {', '.join(ev.red_flags)}")

    entry_price = trade.get("entry_price")
    if entry_price is not None and entry_price > 0 and m.price is not None and m.price > 0:
        drawdown_pct = ((m.price - float(entry_price)) / float(entry_price)) * 100.0
        if drawdown_pct <= EXIT_DRAWDOWN_PCT:
            reasons.append(
                f"Kurssi laskenut {drawdown_pct:.1f} % hälytyshinnasta ({float(entry_price):.2f} -> {m.price:.2f})"
            )

    return reasons


def append_exit_warning_to_report(
    report_path: Path,
    ticker: str,
    name: str,
    price: float,
    currency: str,
    return_pct: Optional[float],
    score: int,
    reasons: list[str],
    now_local: Optional[datetime] = None,
) -> Path:
    """Lisää varoitus- ja luopumistarkistusosion osakkeen raporttisivuun."""
    now_dt = _local_now(now_local)
    curr_sym = "€" if str(currency).upper() == "EUR" else ("$" if str(currency).upper() == "USD" else currency)
    ret_txt = f"{return_pct:+.2f} %" if return_pct is not None else "ei saatavilla"

    section_lines = [
        "",
        f"## ⚠️ Varoitus / Luopumistarkistus ({now_dt.strftime('%d.%m.%Y klo %H:%M %Z')})",
        "",
        f"**Hinta:** {price:.2f} {curr_sym} | **Tuotto hälytyksestä:** {ret_txt} | **Nykyiset pisteet:** {score}/100",
        "",
        "**Varoituksen syyt:**",
    ]
    for reason in reasons:
        section_lines.append(f"- ⚠️ {reason}")
    section_lines.append("")
    section_text = "\n".join(section_lines)

    report_path.parent.mkdir(parents=True, exist_ok=True)
    if report_path.exists():
        existing = report_path.read_text(encoding="utf-8")
        report_path.write_text(existing.rstrip() + "\n" + section_text, encoding="utf-8")
    else:
        header = f"# ⚠️ Luopumistarkistus: {name} ({ticker})\n"
        report_path.write_text(header + section_text, encoding="utf-8")
    return report_path
