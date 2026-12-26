#!/usr/bin/env python3
"""Plots every breach of srwiki's mass-edit policy (300+ non-bot edits in a
rolling 24h window, passed 2026-08-14) since the policy started, on a
logarithmic Y axis starting at the threshold.

Runs locally. It queries the wikireplicas by piping SQL over SSH into the
Toolforge `sql srwiki` CLI, because the bastion has no pymysql. Then it
draws one coloured line per offending user, shown only while that user's
trailing-24h count is at or above the threshold, sampled every 10 minutes.

    python scripts/plot_mass_edit_breaches.py                  # fetch + plot
    python scripts/plot_mass_edit_breaches.py --cache data.tsv # reuse a fetch
    python scripts/plot_mass_edit_breaches.py --refetch --cache data.tsv

Needs matplotlib and numpy locally (not in the app's requirements on purpose).

What counts matches cron/check_mass_edits.py: edits and page creations by
registered users who are not in a bot/user-bot group, minus edits flagged
as bot edits. The mail job reads `recentchanges`, which only keeps ~30
days, so older data comes from `revision` (+ `archive` for edits on pages
deleted since) like this:
  * logged actions are left out by skipping null revisions (same content
    as the parent revision: moves, protections, imports, ...);
  * bot-flagged edits are left out by replaying each candidate's rights log
    and skipping edits made while they held bot/flood/user-bot (flood users
    can still make unflagged edits, so this slightly undercounts them);
  * wherever recentchanges still covers an edit, its rc_bot/rc_source are
    used instead, so the last ~30 days are exact.
Checked against recentchanges on 2026-12-25: ~99% agreement.
"""
import argparse
import bisect
import collections
import datetime as dt
import re
import subprocess
import sys

EDIT_THRESHOLD = 300
WINDOW = dt.timedelta(hours=24)
STEP = dt.timedelta(minutes=10)
POLICY_START = dt.datetime(2026, 8, 14)
EXEMPT_GROUPS = ("bot", "user-bot")          # account excluded entirely
FLAGGING_GROUPS = {"bot", "flood", "user-bot"}  # edits made while held are bot-flagged

DEFAULT_SSH = "dungodung@login.toolforge.org"
DEFAULT_OUT = "mass_edits_offenders.png"

# Categorical palette (dataviz reference slots 1-8, then brown and dark gray).
COLORS = ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17",
          "#6a4ce2", "#ec4647", "#8a5a2b", "#4d4d4d"]


def mw_ts(t):
    return t.strftime("%Y%m%d%H%M%S")


def parse_ts(s):
    return dt.datetime.strptime(s, "%Y%m%d%H%M%S")


def sql(ssh, query):
    """Runs one query through `sql srwiki` on the bastion; returns rows
    (header dropped) as lists of strings."""
    out = subprocess.run(["ssh", ssh, "sql srwiki"], input=query, text=True,
                         capture_output=True, check=True).stdout
    lines = out.splitlines()[1:]
    return [line.split("\t") for line in lines]


def candidates(ssh, since):
    """Actor ids with >= threshold edits in some 25-hour span (a superset of
    anyone who can breach a 24h window), from hourly revision+archive counts."""
    hourly = collections.defaultdict(collections.Counter)
    for table, actor, ts in (("revision", "rev_actor", "rev_timestamp"),
                             ("archive", "ar_actor", "ar_timestamp")):
        rows = sql(ssh, f"SELECT {actor}, LEFT({ts}, 10), COUNT(*) FROM {table} "
                        f"WHERE {ts} >= '{mw_ts(since)}' GROUP BY 1, 2;")
        for a, h, n in rows:
            if a != "NULL" and h != "NULL":
                hourly[int(a)][dt.datetime.strptime(h, "%Y%m%d%H")] += int(n)
    found = []
    for a, hc in hourly.items():
        if sum(hc.values()) < EDIT_THRESHOLD:
            continue
        if any(sum(hc.get(h + dt.timedelta(hours=k), 0) for k in range(25)) >= EDIT_THRESHOLD
               for h in hc):
            found.append(a)
    return found


def _groups(params, key):
    m = re.search(r'"%s";a:\d+:\{(.*?)\}' % re.escape(key), params)
    return re.findall(r's:\d+:"([^"]+)"', m.group(1)) if m else []


def _expiries(params):
    """Per-group expiry from newmetadata, aligned with newgroups' order."""
    if "newmetadata" not in params:
        return []
    meta = params.split('"newmetadata"', 1)[1]
    return [None if e == "N;" else parse_ts(e.split('"')[1])
            for e in re.findall(r'"expiry";(N;|s:\d+:"\d+")', meta)]


def flag_intervals(rights_rows, until):
    """[(start, end)] when the user held any flagging group, replayed from
    their rights log (grant -> removal or expiry)."""
    intervals, held_since, expiry = [], None, None
    for ts, params in rights_rows:
        t = parse_ts(ts)
        if held_since is not None and expiry is not None and expiry <= t:
            intervals.append((held_since, expiry))
            held_since = None
        old, new = _groups(params, "4::oldgroups"), _groups(params, "5::newgroups")
        if held_since is None and FLAGGING_GROUPS & set(old):
            held_since = dt.datetime.min      # already held when the log window opened
        exp = _expiries(params)
        new_exp = [exp[i] if i < len(exp) else None for i, g in enumerate(new) if g in FLAGGING_GROUPS]
        if FLAGGING_GROUPS & set(new):
            if held_since is None:
                held_since = t
            expiry = None if None in new_exp else max(new_exp)
        elif held_since is not None:
            intervals.append((held_since, t))
            held_since, expiry = None, None
    if held_since is not None:
        intervals.append((held_since, min(expiry or until, until)))
    return intervals


def fetch(ssh, since, until):
    """{username: sorted list of counted edit timestamps}."""
    ids = candidates(ssh, since)
    if not ids:
        return {}
    idl = ",".join(map(str, ids))
    exempt = ",".join(f"'{g}'" for g in EXEMPT_GROUPS)
    users = sql(ssh, f"SELECT actor_id, actor_name FROM actor WHERE actor_id IN ({idl}) "
                     f"AND actor_user IS NOT NULL AND actor_user NOT IN "
                     f"(SELECT ug_user FROM user_groups WHERE ug_group IN ({exempt}));")
    names = {int(a): n for a, n in users}
    if not names:
        return {}
    idl = ",".join(map(str, names))

    rights = collections.defaultdict(list)
    for ts, title, params in sql(ssh, f"SELECT log_timestamp, log_title, log_params FROM logging "
                                      f"WHERE log_type = 'rights' AND log_title IN "
                                      f"(SELECT REPLACE(actor_name, ' ', '_') FROM actor WHERE actor_id IN ({idl})) "
                                      f"ORDER BY log_timestamp;"):
        rights[title.replace("_", " ")].append((ts, params))
    flagged = {a: flag_intervals(rights[n], until) for a, n in names.items()}

    rc = collections.defaultdict(list)
    for rid, bot, src in sql(ssh, f"SELECT rc_this_oldid, rc_bot, rc_source FROM recentchanges "
                                  f"WHERE rc_actor IN ({idl});"):
        rc[int(rid)].append((bot == "1", src))
    (rc_oldest,), = sql(ssh, "SELECT MIN(rc_timestamp) FROM recentchanges;")
    rc_from = parse_ts(rc_oldest) + dt.timedelta(minutes=5)  # skip the partially-purged edge

    edits = collections.defaultdict(list)
    revs = sql(ssh, f"SELECT r.rev_actor, r.rev_timestamp, r.rev_id, "
                    f"IF(ps.slot_content_id = s.slot_content_id, 1, 0) "
                    f"FROM revision r JOIN slots s ON s.slot_revision_id = r.rev_id AND s.slot_role_id = 1 "
                    f"LEFT JOIN slots ps ON ps.slot_revision_id = r.rev_parent_id AND ps.slot_role_id = 1 "
                    f"WHERE r.rev_actor IN ({idl}) AND r.rev_timestamp >= '{mw_ts(since)}';")
    for a, ts, rid, is_null in revs:
        a, t, rid = int(a), parse_ts(ts), int(rid)
        if t >= rc_from:
            ok = any(src in ("mw.edit", "mw.new") and not bot for bot, src in rc.get(rid, []))
        else:
            ok = is_null != "1" and not any(s <= t < e for s, e in flagged[a])
        if ok:
            edits[names[a]].append(t)
    for a, ts in sql(ssh, f"SELECT ar_actor, ar_timestamp FROM archive "
                          f"WHERE ar_actor IN ({idl}) AND ar_timestamp >= '{mw_ts(since)}';"):
        a, t = int(a), parse_ts(ts)
        if not any(s <= t < e for s, e in flagged[a]):
            edits[names[a]].append(t)
    return {n: sorted(ts) for n, ts in edits.items()}


def rolling_counts(edits, grid):
    """{username: [count in [t - 24h, t) for t in grid]}, offenders only."""
    out = {}
    for name, ts in edits.items():
        counts = [bisect.bisect_left(ts, t) - bisect.bisect_left(ts, t - WINDOW) for t in grid]
        if max(counts) >= EDIT_THRESHOLD:
            out[name] = counts
    return out


def episodes(grid, counts):
    """[(start, end, peak, peak_time)] of consecutive above-threshold samples."""
    res, i = [], 0
    while i < len(counts):
        if counts[i] >= EDIT_THRESHOLD:
            j = i
            while j + 1 < len(counts) and counts[j + 1] >= EDIT_THRESHOLD:
                j += 1
            k = max(range(i, j + 1), key=counts.__getitem__)
            res.append((grid[i], grid[j], counts[k], grid[k]))
            i = j + 1
        else:
            i += 1
    return res


def plot(grid, series, out):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.dates as md
    import matplotlib.ticker
    import matplotlib.pyplot as plt
    import numpy as np

    order = sorted(series, key=lambda n: next(i for i, c in enumerate(series[n]) if c >= EDIT_THRESHOLD))
    if len(order) > len(COLORS):
        print(f"warning: {len(order)} offenders but only {len(COLORS)} colours; colours repeat",
              file=sys.stderr)
    fig, ax = plt.subplots(figsize=(16, 7), dpi=130)
    for idx, name in enumerate(order):
        color = COLORS[idx % len(COLORS)]
        y = np.array(series[name], float)
        ax.plot(grid, np.where(y >= EDIT_THRESHOLD, y, np.nan), color=color, lw=2, label=name)
        for start, end, peak, peak_t in episodes(grid, series[name]):
            if start == end:
                ax.plot([start], [peak], "o", color=color, ms=5)
            ax.annotate(name, (peak_t, peak), xytext=(0, 6), textcoords="offset points",
                        ha="center", fontsize=7.5, color="#444")
    ax.set_xlim(grid[0], grid[-1])
    ax.set_yscale("log")
    top = max(max(c) for c in series.values())
    ax.set_ylim(EDIT_THRESHOLD, top * 1.08)
    ticks = [EDIT_THRESHOLD, 350, 400, 500, 600, 700, 800, 1000, 1500, 2000, 3000, 5000]
    ax.yaxis.set_major_locator(matplotlib.ticker.FixedLocator([t for t in ticks if t <= top * 1.08]))
    ax.yaxis.set_major_formatter(matplotlib.ticker.ScalarFormatter())
    ax.yaxis.set_minor_locator(matplotlib.ticker.NullLocator())
    ax.xaxis.set_major_locator(md.WeekdayLocator(byweekday=md.MO))
    ax.xaxis.set_major_formatter(md.DateFormatter("%d.%m."))
    ax.tick_params(axis="x", labelsize=8, rotation=45)
    ax.tick_params(axis="y", labelsize=9)
    ax.grid(axis="y", color="#e6e6e6", lw=0.8)
    ax.grid(axis="x", color="#f2f2f2", lw=0.6)
    for s in ("top", "right"):
        ax.spines[s].set_visible(False)
    for s in ("left", "bottom"):
        ax.spines[s].set_color("#999")
    ax.set_ylabel("Измене у претходна 24 часа", fontsize=10, color="#333")
    ax.set_title(f"Прекршаји правила о масовним изменама ({EDIT_THRESHOLD}+ измена / 24 ч), "
                 f"{grid[0]:%d.%m.}–{grid[-1]:%d.%m.%Y.}", fontsize=13, loc="left", color="#191919")
    ax.text(0, -0.14, "Клизни прозор од 24 ч, рачунат на сваких 10 минута (UTC). Не рачунају се измене "
                      "бот-налога, измене са бот/flood ознаком и логоване радње.",
            transform=ax.transAxes, fontsize=8, color="#666")
    ax.legend(loc="upper left", bbox_to_anchor=(1.005, 1), frameon=False, fontsize=9,
              title="Корисник", title_fontsize=9)
    fig.tight_layout()
    fig.savefig(out)


def save_cache(path, edits):
    with open(path, "w", encoding="utf-8") as f:
        for name, ts in edits.items():
            for t in ts:
                f.write(f"{name}\t{mw_ts(t)}\n")


def load_cache(path):
    edits = collections.defaultdict(list)
    with open(path, encoding="utf-8") as f:
        for line in f:
            name, ts = line.rstrip("\n").split("\t")
            edits[name].append(parse_ts(ts))
    return {n: sorted(ts) for n, ts in edits.items()}


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--ssh", default=DEFAULT_SSH, help="Toolforge bastion login (user@host)")
    ap.add_argument("--start", default=POLICY_START.strftime("%Y-%m-%d"),
                    help="first window end, YYYY-MM-DD (default: policy start)")
    ap.add_argument("--end", help="last window end, YYYY-MM-DDTHH:MM UTC (default: now)")
    ap.add_argument("--cache", help="TSV of counted edits; read if it exists, written after a fetch")
    ap.add_argument("--refetch", action="store_true", help="ignore an existing --cache file")
    ap.add_argument("-o", "--out", default=DEFAULT_OUT, help="output image (default: %(default)s)")
    args = ap.parse_args()

    start = dt.datetime.strptime(args.start, "%Y-%m-%d")
    end = dt.datetime.strptime(args.end, "%Y-%m-%dT%H:%M") if args.end else dt.datetime.utcnow()
    end = start + ((end - start) // STEP) * STEP

    import os
    if args.cache and os.path.exists(args.cache) and not args.refetch:
        edits = load_cache(args.cache)
    else:
        edits = fetch(args.ssh, start - WINDOW, end)
        if args.cache:
            save_cache(args.cache, edits)

    grid = [start + i * STEP for i in range((end - start) // STEP + 1)]
    series = rolling_counts(edits, grid)
    if not series:
        print("No breaches in this period.")
        return
    plot(grid, series, args.out)
    print(f"Wrote {args.out}")
    for name in series:
        for s, e, peak, _ in episodes(grid, series[name]):
            print(f"{name}\t{s:%d.%m. %H:%M} -> {e:%d.%m. %H:%M}\tmax {peak}")


if __name__ == "__main__":
    main()
