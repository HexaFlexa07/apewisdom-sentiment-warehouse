"""Reddit top 100: how new entries did over the next 20 trading days, by market cap.

Builds the result tables and the charts of research/market-cap-curve/README.md from the
project's own database tables (apewisdom_daily, ticker_cik, edgar_shares, shares_snapshot,
corporate_action, price_daily):
  results/groups.csv      results by market cap group, with the signals priced at a last close
                          and those without a usable price
  results/limits.csv      results below each cut-off from $25M to $300M
  results/curve.csv       the smoothed curves
  results/robustness.csv  the checks: halves of the period, IWM as the benchmark, without the
                          10 best and 10 worst signals, other kernel widths
  figures/*.png           the two charts
The comparison with stocks outside the Reddit top 100 under "Limitations" in the README is not
part of it. Nothing is fetched from the internet, and the database is only read: the SQLite file
is opened read-only, the MariaDB/MySQL session is set to READ ONLY.

    python3 research/market-cap-curve/build_capcurve.py                  # MariaDB/MySQL from .env
    python3 research/market-cap-curve/build_capcurve.py --sqlite copy.db # a SQLite copy

When more than 5 % of the closed 20-day windows have no usable price, or more than 5 % of the
top-100 ticker-days have no close in the 5 trading days before, it stops without writing
anything (see "Reproduce" in the README).

Method in short (details in the README):
  signal   = a ticker in the ApeWisdom top 100 on a US trading day D that was not in the top 100
             on any of the 20 trading days before D, whether or not its market cap was known
             then; ambiguous word tickers, ETFs and foreign filers (20-F/40-F) are excluded; the
             first 20 trading days of the history are a warm-up (no history to tell "new").
  size     = newest EDGAR cover-page share count filed before D (or the Massive share count
             where stored) x newest close of the 5 trading days before D, split-safe.
  outcome  = total return from the close of D to the close 20 trading days later, minus the
             SPY total return over the same days (percentage points); splits taken out,
             dividends on the ex-date. Without a close on the exit day the last close inside the
             20 days is the exit (SPY still to the exit day); without a close on D or after
             it the signal has no usable price and is only counted.
  bands    = 95 % bootstrap, resampling signal dates and tickers independently (two-way).
"""
import argparse, math, os, pathlib, sqlite3, sys
from datetime import timedelta
import numpy as np, pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(os.path.dirname(HERE)))     # the project root
# The hype warning's selection and market cap rules.
from collectors.hype_warning import (  # noqa: E402
    CLOSE_STALE_TRADING_DAYS, MIN_MCAP, SHARES_STALE_DAYS, TOP_N, edgar_record, is_ambiguous,
    is_etf, massive_record, pick_shares, split_factor)
from collectors.market_sources import ticker_key as key  # noqa: E402

HOLD, NEW_AFTER, WARMUP = 20, 20, 20
B, SEED, BANDWIDTH, MIN_NEFF = 2000, 18, 0.2, 30
GROUPS = [(1e6, 10e6, '<10M'), (10e6, 25e6, '10-25M'), (25e6, 50e6, '25-50M'), (50e6, 100e6, '50-100M'),
          (100e6, 200e6, '100-200M'), (200e6, 300e6, '200-300M'), (300e6, 1e9, '300M-1B'),
          (1e9, 10e9, '1-10B'), (10e9, 1e15, '>10B'), (0, np.inf, 'all'), (0, 100e6, '<100M'),
          (100e6, 300e6, '100-300M'), (300e6, np.inf, '>=300M')]
ROBUST_GROUPS = [(0, 50e6, '<50M'), (50e6, 100e6, '50-100M'), (100e6, np.inf, '>=100M')]
ROBUST_BANDWIDTHS = [0.12, BANDWIDTH, 0.35]
TRIM = 10                   # best and worst signals left out in one of the checks
LIMITS = [25e6, 30e6, 40e6, 50e6, 60e6, 75e6, 100e6, 125e6, 150e6, 200e6, 250e6, 300e6]
MIN_GROUP = 3               # groups with fewer signals are left out of the tables
MAX_MISSING = 0.05          # more 20-day windows than this without a usable price: stop

# ------------------------------------------------------------------ data
def connect(sqlite_path=None):
    """A read-only connection: the SQLite file opened with mode=ro, or the project's
    MariaDB/MySQL database (.env, as the collectors) in a READ ONLY session."""
    if sqlite_path:
        if not os.path.isfile(sqlite_path):
            raise SystemExit(f'No SQLite file at {sqlite_path}')
        return sqlite3.connect(pathlib.Path(sqlite_path).resolve().as_uri() + '?mode=ro', uri=True)
    from dotenv import load_dotenv
    from collectors.collector_common import connect_db
    load_dotenv()
    db = connect_db()
    db.cursor().execute('SET SESSION TRANSACTION READ ONLY')
    return db


def read(db, sql, params=()):
    """A query as a DataFrame. SQL is written with %s placeholders (MariaDB/MySQL);
    for SQLite they become ?."""
    if isinstance(db, sqlite3.Connection):
        sql = sql.replace('%s', '?')
    cur = db.cursor()
    cur.execute(sql, params)
    cols = [c[0] for c in cur.description]
    return pd.DataFrame(cur.fetchall(), columns=cols)


def load(db):
    d = {}
    d['ape'] = read(db, 'SELECT `Date`, `Rank`, Ticker, Name FROM apewisdom_daily WHERE `Rank` <= %s', (TOP_N,))
    d['cik'] = read(db, 'SELECT Ticker, cik, valid_from FROM ticker_cik')
    d['edgar'] = read(db, 'SELECT cik, accn, concept, period_end, shares, filed, form FROM edgar_shares')
    d['massive'] = read(db, 'SELECT `Date`, Ticker, shares, ticker_type FROM shares_snapshot')
    d['ca'] = read(db, 'SELECT Ticker, kind, effective_date, split_from, split_to, amount, currency FROM corporate_action')
    d['px'] = read(db, "SELECT `Date`, Ticker, source, close_ FROM price_daily")
    for k, cols in [('ape', ['Date']), ('cik', ['valid_from']), ('edgar', ['period_end', 'filed']),
                    ('massive', ['Date']), ('ca', ['effective_date']), ('px', ['Date'])]:
        for c in cols:
            d[k][c] = pd.to_datetime(d[k][c]).dt.date
    return d


def prepare(d):
    px = d['px'].copy()
    px['live'] = (px.source == 'massive').astype(int)        # a live row wins over a backfilled one
    px = px.sort_values('live').drop_duplicates(['Date', 'Ticker'], keep='last')
    close = px.pivot(index='Date', columns='Ticker', values='close_').astype(float).sort_index()
    if 'SPY' not in close.columns:
        raise SystemExit('price_daily has no SPY close: the benchmark and the trading calendar come from it.')
    cal = [x for x in close.index if np.isfinite(close.at[x, 'SPY'])]
    close = close.loc[cal]
    splits, divs = {}, {}
    for r in d['ca'].itertuples():
        if r.kind == 'split' and float(r.split_from or 0) > 0 and float(r.split_to or 0) > 0:
            splits.setdefault(key(r.Ticker), {}).setdefault(r.effective_date, float(r.split_to) / float(r.split_from))
        elif r.kind == 'dividend' and r.currency == 'USD' and r.amount is not None:
            divs.setdefault(key(r.Ticker), {}).setdefault(r.effective_date, float(r.amount))
    splits = {k: sorted(v.items()) for k, v in splits.items()}
    cik_of = {key(t): int(c) for t, c, _ in sorted(zip(d['cik'].Ticker, d['cik'].cik, d['cik'].valid_from), key=lambda r: r[2])}
    ed = {}
    for r in zip(d['edgar'].cik.astype(int), d['edgar'].accn, d['edgar'].concept, d['edgar'].period_end,
                 d['edgar'].shares.astype('int64'), d['edgar'].filed, d['edgar'].form):
        ed.setdefault(r[0], []).append(r[1:])
    mas = {}
    for t, dt, s, ty in zip(d['massive'].Ticker, d['massive'].Date, d['massive'].shares, d['massive'].ticker_type):
        mas.setdefault(key(t), []).append((dt, int(s) if s is not None and not pd.isna(s) else None, ty))
    return close, cal, splits, divs, cik_of, ed, mas


# ------------------------------------------------------------------ signals
def daily_lists(d, close, cal, splits, cik_of, ed, mas):
    """(lists, members). lists: (date, ticker, mcap) of the top-100 tickers that pass the filters
    and have a market cap; attrs['no_close'] counts those left out for lack of a close in the
    5 trading days before the day, attrs['checked'] all that passed the filters.
    members: {date: keys of all top-100 tickers except word-like ones and ETFs}, also those
    without a market cap."""
    ci = {x: i for i, x in enumerate(cal)}
    cols = {t: j for j, t in enumerate(close.columns)}
    CL = close.to_numpy()
    foreign = {cik for cik, erows in ed.items()
               if any((r[5] or '').startswith(('20-F', '40-F')) for r in erows)}
    rows, members, no_close, checked = [], {}, 0, 0
    ape = d['ape'][d['ape'].Date.isin(ci)].sort_values('Rank')
    for D, top in ape.groupby('Date'):
        i = ci[D]
        members[D] = set()
        for t, name in zip(top.Ticker, top.Name):
            k = key(t)
            mrows = [r for r in mas.get(k, []) if D - timedelta(days=SHARES_STALE_DAYS) <= r[0] < D]
            types = [r[2] for r in sorted(mrows, key=lambda r: r[0]) if r[2]]
            if is_ambiguous(t) or is_etf(t, name, types[-1] if types else None):
                continue
            members[D].add(k)
            cik = cik_of.get(k)
            if i < 1 or cik in foreign:
                continue
            checked += 1
            nc = None if t not in cols else next(
                ((cal[j], CL[j, cols[t]]) for j in range(i - 1, max(i - 1 - CLOSE_STALE_TRADING_DAYS, -1), -1)
                 if np.isfinite(CL[j, cols[t]])), None)
            if nc is None:
                no_close += 1
                continue
            cdate, cpx = nc
            picked = pick_shares(massive_record(mrows), edgar_record(ed.get(cik, []), D), splits.get(k, []), cdate)
            if not picked:
                continue
            mcap = picked[1] * cpx
            if np.isfinite(mcap) and mcap >= MIN_MCAP:
                rows.append((D, t, mcap))
    out = pd.DataFrame(rows, columns=['date', 'ticker', 'mcap'])
    out.attrs.update(no_close=no_close, checked=checked)
    return out, members


def new_signals(lists, members, cal):
    """The rows of lists whose ticker was in the top 100 on none of the 20 trading days before."""
    ci = {x: i for i, x in enumerate(cal)}
    recent = {D: set().union(*(members.get(x, ()) for x in cal[max(0, ci[D] - NEW_AFTER):ci[D]]))
              for D in lists.date.unique()}
    new = np.array([key(t) not in recent[D] for D, t in zip(lists.date, lists.ticker)], dtype=bool)
    return lists[new].reset_index(drop=True)


def returns(sig, close, cal, splits, divs):
    """The signals with a closed 20-day window and their returns. excess is NaN without a usable
    price (no close on D or none after it); last_close marks an exit at the last close inside
    the window because the exit day has none."""
    ci = {x: i for i, x in enumerate(cal)}
    cols = {t: j for j, t in enumerate(close.columns)}
    CL = close.to_numpy()

    def total(t, i0):
        """(total return to the last close inside the window, trading days held)"""
        j = cols[t]
        k = key(t)
        sp, dv = splits.get(k, []), divs.get(k, {})
        c = np.array([CL[i0 + n, j] * split_factor(sp, cal[i0], cal[i0 + n]) for n in range(HOLD + 1)])
        held = int(np.flatnonzero(np.isfinite(c)).max(initial=0))
        if held == 0 or not np.isfinite(c[0]):
            return np.nan, 0
        div = sum(a * split_factor(sp, cal[i0], x) for x, a in dv.items() if cal[i0] < x <= cal[i0 + held])
        return (c[held] + div) / c[0] - 1, held

    def benchmark(t, i0):
        ret, held = total(t, i0) if t in cols else (np.nan, 0)
        return ret if held == HOLD else np.nan

    out = sig.copy()
    i0 = np.array([ci[x] for x in out.date], dtype=int)
    closed = i0 + HOLD <= len(cal) - 1                       # closed windows only
    out, i0 = out[closed].copy(), i0[closed]
    stock = [total(t, i) for t, i in zip(out.ticker, i0)]
    out['r_stock'] = np.array([ret for ret, _ in stock], dtype=float)
    out['last_close'] = np.array([0 < held < HOLD for _, held in stock], dtype=bool)
    out['r_spy'] = np.array([benchmark('SPY', i) for i in i0], dtype=float)
    out['r_iwm'] = np.array([benchmark('IWM', i) for i in i0], dtype=float)
    out['excess'] = out.r_stock - out.r_spy
    return out


# ------------------------------------------------------------------ statistics
def boot_weights(dates, tickers, b=B, seed=SEED):
    rng = np.random.default_rng(seed)
    du, di = np.unique(np.asarray(dates), return_inverse=True)
    tu, ti = np.unique(np.asarray(tickers), return_inverse=True)
    wd = rng.multinomial(len(du), np.full(len(du), 1 / len(du)), size=b)
    wt = rng.multinomial(len(tu), np.full(len(tu), 1 / len(tu)), size=b)
    return (wd[:, di] * wt[:, ti]).astype(float)


def wmedian(y, W):
    o = np.argsort(y)
    cw = np.cumsum(W[:, o], axis=1)
    med = y[o][(cw >= 0.5 * cw[:, -1:]).argmax(axis=1)]
    med[cw[:, -1] <= 0] = np.nan
    return med


def stats(y, W):
    W = W[W.sum(1) > 0]
    e = dict(n=len(y), mean=y.mean(), median=np.median(y), share_worse=(y < 0).mean())
    for k, v in (('mean', W @ y / W.sum(1)), ('median', wmedian(y, W)), ('share_worse', W @ (y < 0) / W.sum(1))):
        e[k + '_lo'], e[k + '_hi'] = np.nanpercentile(v, [2.5, 97.5])
    return e


def smooth(x, y, grid, h, W=None):
    K = np.exp(-0.5 * ((grid[:, None] - x[None, :]) / h) ** 2)
    W1 = np.ones((1, len(x))) if W is None else W
    den = W1 @ K.T
    mean = (W1 * y) @ K.T / den
    share = (W1 * (y < 0)) @ K.T / den
    med = np.column_stack([wmedian(y, W1 * K[g][None, :]) for g in range(len(grid))])
    neff = K.sum(1) ** 2 / (K ** 2).sum(1)
    return dict(mean=mean, median=med, share=share, neff=neff)


# ------------------------------------------------------------------ charts
TXT = dict(
    title='Reddit top 100: how new entries did over the next 20 trading days, by company size',
    sub='Each dot is one new entry: a stock in the top 100 that was not in it on any of the 20 trading days before\n'
        '(n = {n}, {first} to {last}). Line = smoothed value, shaded = 95 % range. Dotted lines mark $50M, $100M and $300M.',
    mean='Average (mean)', median='Typical signal (median)',
    y='20-day return minus S&P 500\n(percentage points)', x='Market cap before the signal day (log scale)',
    better='better than the S&P 500', worse='worse than the S&P 500',
    clip='▲▼ {k} signals beyond ±{c} drawn at the edge (highest {mx:+.0f}, lowest {mn:+.0f})',
    count='signals\nper bar', hit_title='Reddit top 100: how often new entries trailed the S&P 500 over 20 trading days',
    hit_y='Share that did worse than\nthe S&P 500', coin='50 % = coin flip',
    hit_sub='New entry (signal) = a stock in the top 100 that was not in it on any of the 20 trading days before\n'
            '(n = {n}, {first} to {last}). Line = smoothed share, shaded = 95 % range. Dotted lines mark $50M, $100M and $300M.',
    note='Data: ApeWisdom top 100, SEC EDGAR share counts, Massive day prices. A look back, not a forecast or advice.')
BLUE, GREY, INK, INK2 = '#257de0', '#8c8c8c', '#191919', '#666666'


def _money(v):
    return ('$%gM' % (v / 1e6)) if v < 1e9 else ('$%gB' % (v / 1e9)) if v < 1e12 else ('$%gT' % (v / 1e12))


def _xaxis(ax):
    ticks = [6, 6.5, 7, 7.5, 8, 8.5, 9, 9.5, 10, 10.5, 11, 11.5, 12]
    ax.set_xticks(ticks)
    ax.set_xticklabels([_money(round(10 ** v / 10 ** math.floor(v - 0.01)) * 10 ** math.floor(v - 0.01)) if v % 1
                        else _money(10 ** v) for v in ticks], fontsize=8)
    ax.set_xlim(5.9, 12.2)


def _guides(ax, label=False):
    for v in (50e6, 100e6, 300e6):
        ax.axvline(np.log10(v), color=INK2, lw=0.8, ls=(0, (2, 3)), zorder=1)
        if label:
            ax.text(np.log10(v) + 0.02, 0.97, _money(v), transform=ax.get_xaxis_transform(),
                    ha='left', va='top', fontsize=6.8, color=INK2)


def _style(ax):
    for s in ('top', 'right'):
        ax.spines[s].set_visible(False)
    for s in ('left', 'bottom'):
        ax.spines[s].set_color('#bbbbbb')
    ax.tick_params(colors=INK2, labelsize=8)
    ax.grid(axis='y', color='#e6e6e6', lw=0.8)
    ax.set_axisbelow(True)


def _counts(ax, x):
    edges = np.arange(6.0, 12.26, 0.25)
    n, _ = np.histogram(x, edges)
    ax.bar(edges[:-1] + 0.125, n, width=0.2, color='#bdbdbd', edgecolor='none')
    for c, v in zip(edges[:-1] + 0.125, n):
        if v:
            ax.text(c, v, str(v), ha='center', va='bottom', fontsize=6.5, color=INK2)
    ax.set_ylim(0, n.max() * 1.45)
    ax.set_yticks([])
    ax.set_ylabel(TXT['count'], fontsize=8, color=INK2, rotation=0, ha='right', va='center', labelpad=4)
    _style(ax)
    ax.grid(False)
    ax.spines['left'].set_visible(False)


def plot_curve(df, cur, path, clip=100):
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    x, y = np.log10(df.mcap.to_numpy()), 100 * df.excess.to_numpy()
    g, ok = cur['grid'], cur['est']['neff'] >= MIN_NEFF
    fig = plt.figure(figsize=(10, 9.2), dpi=150)
    gs = fig.add_gridspec(3, 1, height_ratios=[4, 4, 1.0], hspace=0.3, left=0.11, right=0.97, top=0.865, bottom=0.085)
    axes = [fig.add_subplot(gs[0]), fig.add_subplot(gs[1])]
    axes.append(fig.add_subplot(gs[2], sharex=axes[0]))
    for ax, k in zip(axes[:2], ('mean', 'median')):
        inside = np.abs(y) <= clip
        ax.scatter(x[inside], y[inside], s=9, color=GREY, alpha=0.35, linewidths=0, zorder=2)
        hi, lo = y > clip, y < -clip
        ax.scatter(x[hi], np.full(hi.sum(), clip + 4), marker='^', s=22, color=INK2, zorder=3)
        ax.scatter(x[lo], np.full(lo.sum(), -clip - 4), marker='v', s=22, color=INK2, zorder=3)
        ax.axhline(0, color=INK, lw=1.0, zorder=3)
        band = cur['band'][k]
        ax.fill_between(g[ok], 100 * band[0][ok], 100 * band[1][ok], color=BLUE, alpha=0.18, lw=0, zorder=4)
        ax.plot(g[ok], 100 * cur['est'][k][ok], color=BLUE, lw=2.2, zorder=5)
        ax.set_ylim(-clip - 10, clip + 10)
        ax.set_yticks([-100, -50, 0, 50, 100])
        ax.set_yticklabels(['−100', '−50', '0', '+50', '+100'])
        ax.set_ylabel(TXT['y'], fontsize=9, color=INK)
        ax.set_title(TXT[k], loc='left', fontsize=11, color=INK, fontweight='bold')
        box = dict(facecolor='white', edgecolor='none', alpha=0.85, pad=1.5)
        ax.text(12.15, 8, '↑ ' + TXT['better'], ha='right', va='bottom', fontsize=8, color=INK2, bbox=box, zorder=6)
        ax.text(12.15, -8, '↓ ' + TXT['worse'], ha='right', va='top', fontsize=8, color=INK2, bbox=box, zorder=6)
        _guides(ax)
        _style(ax)
        _xaxis(ax)
        plt.setp(ax.get_xticklabels(), visible=False)
        if hi.sum() + lo.sum():
            ax.set_title(TXT['clip'].format(k=int(hi.sum() + lo.sum()), c=clip, mx=float(y.max()), mn=float(y.min())),
                         loc='right', fontsize=7.5, color=INK2)
    _counts(axes[2], x)
    _guides(axes[2], label=True)
    _xaxis(axes[2])
    axes[2].set_xlabel(TXT['x'], fontsize=9, color=INK)
    fig.suptitle(TXT['title'], x=0.11, ha='left', y=0.975, fontsize=12.5, fontweight='bold', color=INK)
    fig.text(0.11, 0.952, TXT['sub'].format(n=len(df), first=df.date.min(), last=df.date.max()), fontsize=9, color=INK2, va='top', linespacing=1.5)
    fig.text(0.11, 0.012, TXT['note'], fontsize=7.5, color=INK2)
    fig.savefig(path, facecolor='white')
    plt.close(fig)


def plot_hitrate(df, cur, path):
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    x = np.log10(df.mcap.to_numpy())
    g, ok = cur['grid'], cur['est']['neff'] >= MIN_NEFF
    fig = plt.figure(figsize=(10, 6.2), dpi=150)
    gs = fig.add_gridspec(2, 1, height_ratios=[4, 1.0], hspace=0.22, left=0.11, right=0.97, top=0.80, bottom=0.13)
    ax = fig.add_subplot(gs[0])
    axc = fig.add_subplot(gs[1], sharex=ax)
    band = cur['band']['share']
    ax.axhline(50, color=INK, lw=1.0, zorder=3)
    ax.text(6.0, 48.5, TXT['coin'], ha='left', va='top', fontsize=8, color=INK2)
    ax.fill_between(g[ok], 100 * band[0][ok], 100 * band[1][ok], color=BLUE, alpha=0.18, lw=0, zorder=4)
    ax.plot(g[ok], 100 * cur['est']['share'][ok], color=BLUE, lw=2.2, zorder=5)
    ax.set_ylim(0, 100)
    ax.set_yticks([0, 25, 50, 75, 100])
    ax.set_yticklabels(['0 %', '25 %', '50 %', '75 %', '100 %'])
    ax.set_ylabel(TXT['hit_y'], fontsize=9, color=INK)
    _guides(ax)
    _style(ax)
    _xaxis(ax)
    plt.setp(ax.get_xticklabels(), visible=False)
    _counts(axc, x)
    _guides(axc, label=True)
    _xaxis(axc)
    axc.set_xlabel(TXT['x'], fontsize=9, color=INK)
    fig.suptitle(TXT['hit_title'], x=0.11, ha='left', y=0.975, fontsize=12, fontweight='bold', color=INK)
    fig.text(0.11, 0.93, TXT['hit_sub'].format(n=len(df), first=df.date.min(), last=df.date.max()), fontsize=9, color=INK2, va='top', linespacing=1.5)
    fig.text(0.11, 0.015, TXT['note'], fontsize=7.5, color=INK2)
    fig.savefig(path, facecolor='white')
    plt.close(fig)


# ------------------------------------------------------------------ main
def curves(df, W, grid, h=BANDWIDTH):
    """The smoothed estimates and their 95 % ranges on a grid of log10(market cap)."""
    x, y = np.log10(df.mcap.to_numpy()), df.excess.to_numpy()
    est = {k: (v[0] if v.ndim == 2 else v) for k, v in smooth(x, y, grid, h).items()}
    bt = smooth(x, y, grid, h, W)
    band = {k: np.nanpercentile(bt[k], [2.5, 97.5], axis=0) for k in ('mean', 'median', 'share')}
    return dict(grid=grid, est=est, band=band)


def price_gaps(df):
    """(closed 20-day windows without a usable price, closed windows)."""
    return int(df.excess.isna().sum()), len(df)


def coverage_message(missing, total, no_close, checked):
    """None when price_daily covers the study well enough, else the reason to stop.

    missing / total: closed 20-day windows without a usable price (no close on the signal day
    or none after it); no_close / checked: top-100 ticker-days without a close in the 5 trading
    days before (no market cap, so a signal there is never found)."""
    gaps = [f'{a} of {b} {what} ({100 * a / b:.0f} %)'
            for a, b, what in ((missing, total, 'closed 20-day windows have no usable price'),
                               (no_close, checked, 'top-100 ticker-days lack a close in the 5 trading days before'))
            if b and a / b > MAX_MISSING]
    if gaps:
        return (f'Price coverage too low: {"; ".join(gaps)} in price_daily (more than {100 * MAX_MISSING:.0f} %). '
                'The results would leave those signals out. price_daily must hold every top-100 ticker from '
                '5 trading days before to 20 trading days after each day it was in the list: rerun the price '
                'backfill once (docs/backfills.md, "Rerun once for the top-100 price coverage"). Nothing was '
                'written.')
    if total == 0:
        return ('No signal with a closed 20-day window: apewisdom_daily, price_daily or the share counts '
                '(backfill/backfill_mcap.py) hold too little data. Nothing was written.')
    return None


def in_group(df, lo, hi):
    return ((df.mcap >= lo) & (df.mcap < hi)).to_numpy()


def group_table(df, unpriced, W):
    """Results by market cap group. last_close: signals (in n) whose exit is a last close before
    the exit day; no_price: signals without a usable price (not in n)."""
    y = df.excess.to_numpy()
    rows = []
    for lo, hi, lab in GROUPS:
        m = in_group(df, lo, hi)
        if m.sum() >= MIN_GROUP:
            rows.append(dict(group=lab, **stats(y[m], W[:, m]), stocks=df.ticker[m].nunique(),
                             days=df.date[m].nunique(), last_close=int(df.last_close[m].sum()),
                             no_price=int(in_group(unpriced, lo, hi).sum())))
    return pd.DataFrame(rows)


def robustness_table(df, W):
    """The checks for the groups below $50M, $50M-100M and from $100M up. The kernel rows are the
    smoothed curve, computed from all signals, at the median market cap of the group's signals."""
    y = df.excess.to_numpy()
    mid = df.date.min() + (df.date.max() - df.date.min()) // 2
    first = (df.date <= mid).to_numpy()
    kept = np.zeros(len(df), bool)
    kept[np.argsort(y, kind='stable')[TRIM:len(df) - TRIM]] = True
    iwm = (df.r_stock - df.r_iwm).to_numpy()
    checks = [('main result', np.ones(len(df), bool), y),
              (f'first half (to {mid})', first, y), (f'second half (after {mid})', ~first, y),
              ('IWM instead of SPY', np.isfinite(iwm), iwm),
              (f'without the {TRIM} best and {TRIM} worst', kept, y)]
    groups = [(lab, in_group(df, lo, hi)) for lo, hi, lab in ROBUST_GROUPS]
    rows = [dict(check=check, group=lab, **stats(v[use & m], W[:, use & m]))
            for check, use, v in checks for lab, m in groups if (use & m).sum() >= MIN_GROUP]
    groups = [(lab, m, df.mcap[m].median()) for lab, m in groups if m.sum() >= MIN_GROUP]
    for h in ROBUST_BANDWIDTHS:
        cur = curves(df, W, np.log10([at for _, _, at in groups]), h)
        for g, (lab, m, at) in enumerate(groups):
            row = dict(check=f'kernel width {h}', group=lab, n=int(m.sum()))
            for k, name in (('mean', 'mean'), ('median', 'median'), ('share', 'share_worse')):
                row.update({name: cur['est'][k][g], name + '_lo': cur['band'][k][0][g], name + '_hi': cur['band'][k][1][g]})
            rows.append(dict(row, at_mcap_usd=round(at), n_eff=round(cur['est']['neff'][g], 1)))
    return pd.DataFrame(rows)


def summarize(df, unpriced):
    """(groups, limits, robustness, curve table, curves) of the signals with a 20-day result;
    unpriced: the signals without a usable price, which are only counted."""
    W = boot_weights(df.date, df.ticker)
    y = df.excess.to_numpy()
    lim = []
    for L in LIMITS:
        m = in_group(df, 0, L)
        if m.sum() >= MIN_GROUP:
            lim.append(dict(limit=L, **stats(y[m], W[:, m])))
    cur = curves(df, W, np.round(np.arange(6.0, 12.101, 0.05), 3))
    curve_tab = pd.DataFrame({'log10_mcap': cur['grid'], 'mcap_usd': 10 ** cur['grid'], 'n_eff': cur['est']['neff'],
                              **{f'{k}{s}': v for k in ('mean', 'median', 'share') for s, v in
                                 (('', cur['est'][k]), ('_lo', cur['band'][k][0]), ('_hi', cur['band'][k][1]))}})
    curve_tab = curve_tab[curve_tab.n_eff >= MIN_NEFF]
    return group_table(df, unpriced, W), pd.DataFrame(lim), robustness_table(df, W), curve_tab, cur


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    ap.add_argument('--sqlite', help='read a SQLite copy of the database instead of MariaDB/MySQL')
    ap.add_argument('--out', default=HERE, help='folder for figures/ and results/ (default: next to this script)')
    args = ap.parse_args(argv)

    db = connect(args.sqlite)
    try:
        d = load(db)
    finally:
        db.close()
    close, cal, splits, divs, cik_of, ed, mas = prepare(d)
    lists, members = daily_lists(d, close, cal, splits, cik_of, ed, mas)
    print(f'top-100 ticker-days after the filters: {lists.attrs["checked"]}; '
          f'without a close in the 5 trading days before: {lists.attrs["no_close"]}')
    sig = new_signals(lists, members, cal)
    if members:
        warm_end = cal[min(cal.index(min(members)) + WARMUP, len(cal) - 1)]
        print(f'top-100 ticker-days with a market cap: {len(lists)}; new signals: {len(sig)}; '
              f'warm-up ends {warm_end}')
        sig = sig[sig.date >= warm_end]
    closed = returns(sig, close, cal, splits, divs)
    missing, total = price_gaps(closed)
    print(f'closed signals: {total}; exit at a last close before the exit day: {closed.last_close.sum()}; '
          f'without a usable price: {missing}')
    problem = coverage_message(missing, total, lists.attrs['no_close'], lists.attrs['checked'])
    if problem:
        print(problem, file=sys.stderr)
        return 2
    df, unpriced = closed[closed.excess.notna()].reset_index(drop=True), closed[closed.excess.isna()]
    print(f'signals with a result: {len(df)} ({df.date.min()} .. {df.date.max()})')
    groups, limits, robustness, curve_tab, cur = summarize(df, unpriced)

    os.makedirs(os.path.join(args.out, 'figures'), exist_ok=True)
    os.makedirs(os.path.join(args.out, 'results'), exist_ok=True)
    res = os.path.join(args.out, 'results')
    pct = lambda t: t.assign(**{c: (100 * t[c]).round(2) for c in t.columns if c.startswith(('mean', 'median', 'share'))})
    pct(groups).to_csv(os.path.join(res, 'groups.csv'), index=False)
    pct(limits).to_csv(os.path.join(res, 'limits.csv'), index=False)
    pct(robustness).to_csv(os.path.join(res, 'robustness.csv'), index=False)
    pct(curve_tab).round({'log10_mcap': 3, 'mcap_usd': 0, 'n_eff': 1}).to_csv(os.path.join(res, 'curve.csv'), index=False)
    plot_curve(df, cur, os.path.join(args.out, 'figures', 'curve.png'))
    plot_hitrate(df, cur, os.path.join(args.out, 'figures', 'hitrate.png'))
    with pd.option_context('display.width', 200, 'display.max_columns', 20):
        print(pct(groups).round(1).to_string(index=False))
        print(pct(limits).round(1).to_string(index=False))
        print(pct(robustness).round(1).to_string(index=False))
    return 0


if __name__ == '__main__':
    sys.exit(main())
