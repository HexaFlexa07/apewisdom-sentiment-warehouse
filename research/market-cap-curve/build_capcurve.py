"""Reddit top 100: how new entries did over the next 20 trading days, by market cap.

Builds every table and chart of research/market-cap-curve/README.md from the project's own
database tables (apewisdom_daily, ticker_cik, edgar_shares, shares_snapshot,
corporate_action, price_daily). Nothing is fetched from the internet, and the database is
only read: the SQLite file is opened read-only, the MariaDB/MySQL session is set to READ ONLY.

    python3 research/market-cap-curve/build_capcurve.py                  # MariaDB/MySQL from .env
    python3 research/market-cap-curve/build_capcurve.py --sqlite copy.db # a SQLite copy
    python3 research/market-cap-curve/build_capcurve.py --lang de        # German chart labels

When more than 5 % of the closed 20-day windows lack the entry or the exit close in
price_daily, it stops without writing anything (see "Reproduce" in the README).

Method in short (details in the README):
  signal   = a ticker in the ApeWisdom top 100 on a US trading day D that was not named in
             the 20 trading days before (named = part of a day's list that had a new ticker);
             ambiguous word tickers and ETFs are excluded; the first 20 trading days of the
             history are a warm-up (no history to tell "new").
  size     = newest EDGAR cover-page share count filed before D (domestic filers; Massive
             share count where stored) x newest close of the 5 trading days before D, split-safe.
  outcome  = total return from the close of D to the close 20 trading days later, minus the
             SPY total return over the same days (percentage points); splits taken out,
             dividends on the ex-date.
  bands    = 95 % bootstrap, resampling signal dates and tickers independently (two-way).
"""
import argparse, math, os, pathlib, sqlite3, sys
from datetime import timedelta
import numpy as np, pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(os.path.dirname(HERE)))     # the project root
# The hype warning's selection rules: word-like tickers, ETFs, split factors.
from collectors.hype_warning import TOP_N, is_ambiguous, is_etf, split_factor  # noqa: E402
from collectors.market_sources import ticker_key as key  # noqa: E402

HOLD, NEW_AFTER, WARMUP = 20, 20, 20
MIN_MCAP, SHARES_STALE_DAYS, CLOSE_STALE, EDGAR_VS_MASSIVE_MAX = 1e6, 400, 5, 2.5
B, SEED, BANDWIDTH, MIN_NEFF = 2000, 18, 0.2, 30
GROUPS = [(1e6, 10e6, '<10M'), (10e6, 25e6, '10-25M'), (25e6, 50e6, '25-50M'), (50e6, 100e6, '50-100M'),
          (100e6, 200e6, '100-200M'), (200e6, 300e6, '200-300M'), (300e6, 1e9, '300M-1B'),
          (1e9, 10e9, '1-10B'), (10e9, 1e15, '>10B')]
LIMITS = [25e6, 30e6, 40e6, 50e6, 60e6, 75e6, 100e6, 125e6, 150e6, 200e6, 250e6, 300e6]
MIN_GROUP = 3               # groups with fewer signals are left out of the tables
MAX_MISSING = 0.05          # more 20-day windows than this without prices: stop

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


def edgar_record(rows, day, allow_foreign=False):
    rows = [r for r in rows if r[3] and r[3] > 0 and r[4] < day]
    foreign = any((r[5] or '').startswith(('20-F', '40-F')) for r in rows)
    if foreign and not allow_foreign:
        return None
    if any(r[1].startswith('dei:') for r in rows):
        rows = [r for r in rows if r[1].startswith('dei:')]
    if not rows:
        return None
    _, _, asof, shares, _, _ = max(rows, key=lambda r: (r[2], r[4], r[0]))
    return {'asof': asof, 'shares': int(shares), 'source': 'edgar_foreign' if foreign else 'edgar'}


def massive_record(rows):
    rows = [r for r in rows if r[1] and r[1] > 0]
    if not rows:
        return None
    asof, shares, _ = max(rows, key=lambda r: r[0])
    return {'asof': asof, 'shares': int(shares), 'source': 'massive'}


def pick_shares(m, e, sp, close_date):
    def basis(rec):
        return rec['shares'] * split_factor(sp, rec['asof'], close_date)
    cands = [r for r in (m, e) if r and (close_date - r['asof']).days <= SHARES_STALE_DAYS]
    if not cands:
        return None
    if len(cands) == 2:
        if abs(math.log(basis(cands[1]) / basis(cands[0]))) > math.log(EDGAR_VS_MASSIVE_MAX):
            return cands[0], basis(cands[0])
        chosen = cands[0] if cands[0]['asof'] > cands[1]['asof'] else cands[1]
    else:
        chosen = cands[0]
    return chosen, basis(chosen)


# ------------------------------------------------------------------ signals
def daily_lists(d, close, cal, splits, cik_of, ed, mas):
    """(date, ticker, mcap) of the top-100 tickers that pass the hype warning's filters and
    have a market cap; attrs['no_close'] counts those left out for lack of a close in the
    5 trading days before the day, attrs['checked'] all that passed the filters."""
    ci = {x: i for i, x in enumerate(cal)}
    cols = {t: j for j, t in enumerate(close.columns)}
    CL = close.to_numpy()
    rows, no_close, checked = [], 0, 0
    ape = d['ape'][d['ape'].Date.isin(ci)]
    for D, top in ape.groupby('Date'):
        i = ci[D]
        if i < 1:
            continue
        for t, name in zip(top.sort_values('Rank').Ticker, top.sort_values('Rank').Name):
            k = key(t)
            mrows = [r for r in mas.get(k, []) if D - timedelta(days=SHARES_STALE_DAYS) <= r[0] < D]
            types = [r[2] for r in sorted(mrows, key=lambda r: r[0]) if r[2]]
            mtype = types[-1] if types else None
            if is_ambiguous(t) or is_etf(t, name, mtype):
                continue
            checked += 1
            nc = None if t not in cols else next(
                ((cal[j], CL[j, cols[t]]) for j in range(i - 1, max(i - 1 - CLOSE_STALE, -1), -1)
                 if np.isfinite(CL[j, cols[t]])), None)
            if nc is None:
                no_close += 1
                continue
            cdate, cpx = nc
            cik = cik_of.get(k)
            if cik is None and not mrows:
                continue
            sp = splits.get(k, [])
            rec = None
            e = edgar_record(ed.get(cik, []), D) if cik is not None else None
            if e is None and cik is not None:
                ef = edgar_record(ed.get(cik, []), D, allow_foreign=True)
                if ef is not None and ef['source'] == 'edgar_foreign' and mtype != 'ADRC':
                    picked = pick_shares(massive_record(mrows), ef, sp, cdate)
                    if picked:
                        rec, sh = picked
                        if rec['source'] == 'edgar_foreign':
                            continue                      # foreign filers are left out (as the warning does)
            if rec is None:
                picked = pick_shares(massive_record(mrows), e, sp, cdate)
                if not picked:
                    continue
                rec, sh = picked
            mcap = sh * cpx
            if np.isfinite(mcap) and mcap >= MIN_MCAP:
                rows.append((D, t, mcap))
    out = pd.DataFrame(rows, columns=['date', 'ticker', 'mcap'])
    out.attrs.update(no_close=no_close, checked=checked)
    return out


def new_signals(lists, cal, max_mcap=np.inf):
    """the message rule: a list is sent when it has a ticker no sent list of the last 20 days named."""
    ci = {x: i for i, x in enumerate(cal)}
    sub = lists[lists.mcap < max_mcap]
    by_day = {x: g for x, g in sub.groupby('date')}
    named, out = {}, []
    for D in sorted(by_day):
        i = ci[D]
        recent = set().union(*[named.get(cal[j], set()) for j in range(max(0, i - NEW_AFTER), i)])
        g = by_day[D]
        new = [t for t in g.ticker if key(t) not in recent]
        named[D] = {key(t) for t in g.ticker} if new else set()
        if new:
            out.append(g[g.ticker.isin(new)])
    return pd.concat(out, ignore_index=True)


def returns(sig, close, cal, splits, divs):
    ci = {x: i for i, x in enumerate(cal)}
    cols = {t: j for j, t in enumerate(close.columns)}
    CL = close.to_numpy()

    def total(t, i0):
        j = cols[t]
        k = key(t)
        sp, dv = splits.get(k, []), divs.get(k, {})
        c = np.array([CL[i0 + n, j] * split_factor(sp, cal[i0], cal[i0 + n]) for n in range(HOLD + 1)])
        if not (np.isfinite(c[0]) and np.isfinite(c[-1])):
            return np.nan                                    # no entry or no exit price stored
        div = sum(a * split_factor(sp, cal[i0], x) for x, a in dv.items() if cal[i0] < x <= cal[i0 + HOLD])
        return (c[-1] + div) / c[0] - 1

    out = sig.copy()
    out['i0'] = [ci[x] for x in out.date]
    out = out[out.i0 + HOLD <= len(cal) - 1].copy()          # closed windows only
    out['r_stock'] = [total(t, i) for t, i in zip(out.ticker, out.i0)]
    out['r_spy'] = [total('SPY', i) for i in out.i0]
    out['r_iwm'] = [total('IWM', i) if 'IWM' in cols else np.nan for i in out.i0]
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
TXT = {
    'en': dict(
        title='Reddit top 100: how new entries did over the next 20 trading days, by company size',
        sub='Each dot is one stock on the day it newly entered the list (n = {n}, {first} to {last}).\n'
            'Line = smoothed value, shaded = 95 % range. Dotted lines mark $50M, $100M and $300M.',
        mean='Average (mean)', median='Typical stock (median)',
        y='20-day return minus S&P 500\n(percentage points)', x='Market cap before the signal day (log scale)',
        better='better than the S&P 500', worse='worse than the S&P 500',
        clip='▲▼ {k} signals beyond ±{c} drawn at the edge (highest {mx:+.0f}, lowest {mn:+.0f})',
        count='signals\nper bar', hit_title='Reddit top 100: how often new entries trailed the S&P 500 over 20 trading days',
        hit_y='Share that did worse than\nthe S&P 500', coin='50 % = coin flip',
        hit_sub='Signals = stocks on the day they newly entered the list (n = {n}, {first} to {last}).\n'
                'Line = smoothed share, shaded = 95 % range. Dotted lines mark $50M, $100M and $300M.',
        note='Data: ApeWisdom top 100, SEC EDGAR share counts, Massive day prices. A look back, not a forecast or advice.',
        money=lambda v: ('$%gM' % (v / 1e6)) if v < 1e9 else ('$%gB' % (v / 1e9)) if v < 1e12 else ('$%gT' % (v / 1e12))),
    'de': dict(
        title='Reddit-Top-100: neue Aktien in den 20 Handelstagen danach, nach Börsenwert',
        sub='Jeder Punkt ist eine Aktie am Tag, an dem sie neu in die Liste kam (n = {n}, {first} bis {last}).\n'
            'Linie = geglätteter Wert, Fläche = 95-%-Bereich. Gepunktete Linien: 50 Mio., 100 Mio. und 300 Mio. $.',
        mean='Durchschnitt (Mittelwert)', median='Typische Aktie (Median)',
        y='Rendite über 20 Tage minus S&P 500\n(Prozentpunkte)', x='Börsenwert vor dem Signaltag (logarithmische Achse)',
        better='besser als der S&P 500', worse='schlechter als der S&P 500',
        clip='▲▼ {k} Signale jenseits von ±{c} am Rand gezeichnet (höchstes {mx:+.0f}, tiefstes {mn:+.0f})',
        count='Signale\nje Balken', hit_title='Reddit-Top-100: Wie oft neue Aktien in 20 Handelstagen hinter dem S&P 500 lagen',
        hit_y='Anteil schlechter als\nder S&P 500', coin='50 % = Münzwurf',
        hit_sub='Signale = Aktien am Tag, an dem sie neu in die Liste kamen (n = {n}, {first} bis {last}).\n'
                'Linie = geglätteter Anteil, Fläche = 95-%-Bereich. Gepunktete Linien: 50 Mio., 100 Mio. und 300 Mio. $.',
        note='Daten: ApeWisdom-Top-100, SEC-EDGAR-Aktienzahlen, Massive-Tageskurse. Ein Rückblick, keine Prognose, keine Anlageberatung.',
        money=lambda v: ('%g Mio. $' % (v / 1e6)) if v < 1e9 else ('%g Mrd. $' % (v / 1e9)) if v < 1e12 else ('%g Bio. $' % (v / 1e12))),
}
BLUE, GREY, INK, INK2 = '#257de0', '#8c8c8c', '#191919', '#666666'


def _xaxis(ax, T):
    ticks = [6, 6.5, 7, 7.5, 8, 8.5, 9, 9.5, 10, 10.5, 11, 11.5, 12]
    ax.set_xticks(ticks)
    ax.set_xticklabels([T['money'](round(10 ** v / 10 ** math.floor(v - 0.01)) * 10 ** math.floor(v - 0.01)) if v % 1
                        else T['money'](10 ** v) for v in ticks], fontsize=8)
    ax.set_xlim(5.9, 12.2)


def _guides(ax, T, label=False):
    for v in (50e6, 100e6, 300e6):
        ax.axvline(np.log10(v), color=INK2, lw=0.8, ls=(0, (2, 3)), zorder=1)
        if label:
            ax.text(np.log10(v) + 0.02, 0.97, T['money'](v).replace(' $', ''), transform=ax.get_xaxis_transform(),
                    ha='left', va='top', fontsize=6.8, color=INK2)


def _style(ax):
    for s in ('top', 'right'):
        ax.spines[s].set_visible(False)
    for s in ('left', 'bottom'):
        ax.spines[s].set_color('#bbbbbb')
    ax.tick_params(colors=INK2, labelsize=8)
    ax.grid(axis='y', color='#e6e6e6', lw=0.8)
    ax.set_axisbelow(True)


def _counts(ax, x, T):
    edges = np.arange(6.0, 12.26, 0.25)
    n, _ = np.histogram(x, edges)
    ax.bar(edges[:-1] + 0.125, n, width=0.2, color='#bdbdbd', edgecolor='none')
    for c, v in zip(edges[:-1] + 0.125, n):
        if v:
            ax.text(c, v, str(v), ha='center', va='bottom', fontsize=6.5, color=INK2)
    ax.set_ylim(0, n.max() * 1.45)
    ax.set_yticks([])
    ax.set_ylabel(T['count'], fontsize=8, color=INK2, rotation=0, ha='right', va='center', labelpad=4)
    _style(ax)
    ax.grid(False)
    ax.spines['left'].set_visible(False)


def plot_curve(df, cur, path, lang='en', clip=100):
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    T = TXT[lang]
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
        ax.set_ylabel(T['y'], fontsize=9, color=INK)
        ax.set_title(T[k], loc='left', fontsize=11, color=INK, fontweight='bold')
        box = dict(facecolor='white', edgecolor='none', alpha=0.85, pad=1.5)
        ax.text(12.15, 8, '↑ ' + T['better'], ha='right', va='bottom', fontsize=8, color=INK2, bbox=box, zorder=6)
        ax.text(12.15, -8, '↓ ' + T['worse'], ha='right', va='top', fontsize=8, color=INK2, bbox=box, zorder=6)
        _guides(ax, T)
        _style(ax)
        _xaxis(ax, T)
        plt.setp(ax.get_xticklabels(), visible=False)
        if hi.sum() + lo.sum():
            ax.set_title(T['clip'].format(k=int(hi.sum() + lo.sum()), c=clip, mx=float(y.max()), mn=float(y.min())),
                         loc='right', fontsize=7.5, color=INK2)
    _counts(axes[2], x, T)
    _guides(axes[2], T, label=True)
    _xaxis(axes[2], T)
    axes[2].set_xlabel(T['x'], fontsize=9, color=INK)
    fig.suptitle(T['title'], x=0.11, ha='left', y=0.975, fontsize=12.5, fontweight='bold', color=INK)
    fig.text(0.11, 0.952, T['sub'].format(n=len(df), first=df.date.min(), last=df.date.max()), fontsize=9, color=INK2, va='top', linespacing=1.5)
    fig.text(0.11, 0.012, T['note'], fontsize=7.5, color=INK2)
    fig.savefig(path, facecolor='white')
    plt.close(fig)


def plot_hitrate(df, cur, path, lang='en'):
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    T = TXT[lang]
    x = np.log10(df.mcap.to_numpy())
    g, ok = cur['grid'], cur['est']['neff'] >= MIN_NEFF
    fig = plt.figure(figsize=(10, 6.2), dpi=150)
    gs = fig.add_gridspec(2, 1, height_ratios=[4, 1.0], hspace=0.22, left=0.11, right=0.97, top=0.80, bottom=0.13)
    ax = fig.add_subplot(gs[0])
    axc = fig.add_subplot(gs[1], sharex=ax)
    band = cur['band']['share']
    ax.axhline(50, color=INK, lw=1.0, zorder=3)
    ax.text(6.0, 48.5, T['coin'], ha='left', va='top', fontsize=8, color=INK2)
    ax.fill_between(g[ok], 100 * band[0][ok], 100 * band[1][ok], color=BLUE, alpha=0.18, lw=0, zorder=4)
    ax.plot(g[ok], 100 * cur['est']['share'][ok], color=BLUE, lw=2.2, zorder=5)
    ax.set_ylim(0, 100)
    ax.set_yticks([0, 25, 50, 75, 100])
    ax.set_yticklabels(['0 %', '25 %', '50 %', '75 %', '100 %'])
    ax.set_ylabel(T['hit_y'], fontsize=9, color=INK)
    _guides(ax, T)
    _style(ax)
    _xaxis(ax, T)
    plt.setp(ax.get_xticklabels(), visible=False)
    _counts(axc, x, T)
    _guides(axc, T, label=True)
    _xaxis(axc, T)
    axc.set_xlabel(T['x'], fontsize=9, color=INK)
    fig.suptitle(T['hit_title'], x=0.11, ha='left', y=0.975, fontsize=12, fontweight='bold', color=INK)
    fig.text(0.11, 0.93, T['hit_sub'].format(n=len(df), first=df.date.min(), last=df.date.max()), fontsize=9, color=INK2, va='top', linespacing=1.5)
    fig.text(0.11, 0.015, T['note'], fontsize=7.5, color=INK2)
    fig.savefig(path, facecolor='white')
    plt.close(fig)


# ------------------------------------------------------------------ main
def curves(df):
    grid = np.round(np.arange(6.0, 12.101, 0.05), 3)
    x, y = np.log10(df.mcap.to_numpy()), df.excess.to_numpy()
    est = {k: (v[0] if v.ndim == 2 else v) for k, v in smooth(x, y, grid, BANDWIDTH).items()}
    bt = smooth(x, y, grid, BANDWIDTH, boot_weights(df.date, df.ticker))
    band = {k: np.nanpercentile(bt[k], [2.5, 97.5], axis=0) for k in ('mean', 'median', 'share')}
    return dict(grid=grid, est=est, band=band)


def price_gaps(df):
    """(closed 20-day windows without the entry or the exit close, closed windows)."""
    return int(df.excess.isna().sum()), len(df)


def coverage_message(missing, total, no_close, checked):
    """None when price_daily covers the study well enough, else the reason to stop.

    missing / total: closed 20-day windows without the entry or the exit close;
    no_close / checked: top-100 ticker-days without a close in the 5 trading days before
    (no market cap, so a signal there is never found)."""
    if total == 0:
        return 'No closed 20-day window: apewisdom_daily or price_daily holds too little data.'
    gaps = [f'{a} of {b} {what} ({100 * a / b:.0f} %)'
            for a, b, what in ((missing, total, 'closed 20-day windows lack the entry or the exit close'),
                               (no_close, checked, 'top-100 ticker-days lack a close in the 5 trading days before'))
            if b and a / b > MAX_MISSING]
    if not gaps:
        return None
    return (f'Price coverage too low: {"; ".join(gaps)} in price_daily (more than {100 * MAX_MISSING:.0f} %). '
            'The results would leave those signals out. price_daily must hold every top-100 ticker from '
            '5 trading days before to 20 trading days after each day it was in the list: rerun the price '
            'backfill once (docs/backfills.md, "Rerun once for the top-100 price coverage"). Nothing was '
            'written. --allow-gaps computes the results anyway, without those signals.')


def summarize(df):
    """(groups, limits, curve table, curves) of the signals with a 20-day result."""
    W = boot_weights(df.date, df.ticker)
    y = df.excess.to_numpy()
    sizes = [(lab, ((df.mcap >= lo) & (df.mcap < hi)).to_numpy()) for lo, hi, lab in GROUPS]
    sizes += [('all', np.ones(len(df), bool)), ('<100M', (df.mcap < 100e6).to_numpy()),
              ('100-300M', ((df.mcap >= 100e6) & (df.mcap < 300e6)).to_numpy()), ('>=300M', (df.mcap >= 300e6).to_numpy())]
    groups = pd.DataFrame([dict(group=lab, **stats(y[m], W[:, m])) for lab, m in sizes if m.sum() >= MIN_GROUP])
    lim = []
    for L in LIMITS:
        m = (df.mcap < L).to_numpy()
        if m.sum() >= MIN_GROUP:
            lim.append(dict(limit=L, **stats(y[m], W[:, m])))
    limits = pd.DataFrame(lim)
    cur = curves(df)
    curve_tab = pd.DataFrame({'log10_mcap': cur['grid'], 'mcap_usd': 10 ** cur['grid'], 'n_eff': cur['est']['neff'],
                              **{f'{k}{s}': v for k in ('mean', 'median', 'share') for s, v in
                                 (('', cur['est'][k]), ('_lo', cur['band'][k][0]), ('_hi', cur['band'][k][1]))}})
    curve_tab = curve_tab[curve_tab.n_eff >= MIN_NEFF]
    return groups, limits, curve_tab, cur


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    ap.add_argument('--sqlite', help='read a SQLite copy of the database instead of MariaDB/MySQL')
    ap.add_argument('--lang', default='en', choices=['en', 'de'])
    ap.add_argument('--out', default=HERE, help='folder for figures/ and results/ (default: next to this script)')
    ap.add_argument('--max-mcap', type=float, default=np.inf, help='only for checks: the old rule with an upper limit, e.g. 300e6')
    ap.add_argument('--keep-warmup', action='store_true', help='keep signals of the first 20 trading days')
    ap.add_argument('--allow-gaps', action='store_true',
                    help='compute the results even when more than 5 %% of the 20-day windows lack prices')
    args = ap.parse_args(argv)

    db = connect(args.sqlite)
    try:
        d = load(db)
    finally:
        db.close()
    close, cal, splits, divs, cik_of, ed, mas = prepare(d)
    lists = daily_lists(d, close, cal, splits, cik_of, ed, mas)
    print(f'top-100 ticker-days after the filters: {lists.attrs["checked"]}; '
          f'without a close in the 5 trading days before: {lists.attrs["no_close"]}')
    sig = new_signals(lists, cal, args.max_mcap)
    if sig.empty:
        raise SystemExit('No signal found: apewisdom_daily, the share counts or price_daily hold too little data.')
    first_day = min(x for x in d['ape'].Date if x in set(cal))
    warm_end = cal[min(cal.index(first_day) + WARMUP, len(cal) - 1)]
    print(f'top-100 ticker-days with a market cap: {len(lists)}; new signals: {len(sig)} '
          f'({sig.date.min()} .. {sig.date.max()}); warm-up ends {warm_end}')
    if not args.keep_warmup:
        sig = sig[sig.date >= warm_end]
    df = returns(sig, close, cal, splits, divs)
    missing, total = price_gaps(df)
    print(f'closed signals: {total}; without an entry or exit close in price_daily: {missing}')
    problem = coverage_message(missing, total, lists.attrs['no_close'], lists.attrs['checked'])
    if problem and (total == 0 or not args.allow_gaps):
        print(problem, file=sys.stderr)
        return 2
    if problem:
        print('WARNING: ' + problem.replace(' Nothing was written.', ''), file=sys.stderr)
    df = df[df.excess.notna()].reset_index(drop=True)
    groups, limits, curve_tab, cur = summarize(df)

    os.makedirs(os.path.join(args.out, 'figures'), exist_ok=True)
    os.makedirs(os.path.join(args.out, 'results'), exist_ok=True)
    res = os.path.join(args.out, 'results')
    pct = lambda t: t.assign(**{c: (100 * t[c]).round(2) for c in t.columns if c.startswith(('mean', 'median', 'share'))})
    pct(groups).to_csv(os.path.join(res, 'groups.csv'), index=False)
    pct(limits).to_csv(os.path.join(res, 'limits.csv'), index=False)
    pct(curve_tab).round({'log10_mcap': 3, 'mcap_usd': 0, 'n_eff': 1}).to_csv(os.path.join(res, 'curve.csv'), index=False)
    suffix = '' if args.lang == 'en' else '_de'
    plot_curve(df, cur, os.path.join(args.out, 'figures', f'curve{suffix}.png'), args.lang)
    plot_hitrate(df, cur, os.path.join(args.out, 'figures', f'hitrate{suffix}.png'), args.lang)
    with pd.option_context('display.width', 200, 'display.max_columns', 20):
        print(pct(groups).round(1).to_string(index=False))
        print(pct(limits).round(1).to_string(index=False))
    return 0


if __name__ == '__main__':
    sys.exit(main())
