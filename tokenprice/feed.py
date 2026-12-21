"""
The feed on disk.

    prices/latest.json          every (provider, model) from the most recent run
    prices/history/YYYY-MM-DD.jsonl   one line per record, appended only when a price changed
    prices/spread.json          per-model price spread across providers, latest

`write_run` is what the hourly Action calls. `load_latest` is what the package
reads. Both are plain files so the feed works from a raw GitHub URL with no
server behind it.
"""
from __future__ import annotations

import json
import re
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from .schema import Record

_PKG = Path(__file__).resolve().parent
# In a source checkout the live feed lives in <repo>/prices (written hourly by CI).
# An installed wheel has no repo, so it reads the snapshot bundled at build time
# into tokenprice/_snapshot (see setup.py).
_REPO_PRICES = _PKG.parent / "prices"
SNAPSHOT = _PKG / "_snapshot"
ROOT = _REPO_PRICES if (_PKG.parent / "pyproject.toml").exists() and _REPO_PRICES.is_dir() else SNAPSHOT


def write_run(records: list[Record], root: Path | None = None, read_at: str | None = None) -> dict:
    root = root or ROOT
    if not records:
        raise ValueError("refusing to write an empty run")
    read_at = read_at or records[0].read_at
    root.mkdir(parents=True, exist_ok=True)
    (root / "history").mkdir(exist_ok=True)

    prev_records = load_latest(root)
    prev = {_key(r): _price_tuple(r) for r in prev_records}
    changed = [r for r in records if prev.get(_key(r)) != _price_tuple(r)]
    removed = [r for r in prev_records if _key(r) not in {_key(x) for x in records}]
    # a listing that vanished is a change too (provider dropped the model)
    exports = ["latest.json", "latest.csv", "litellm.json", "spread.json", "spread.svg", "markup.json"]
    missing = [f for f in exports if not (root / f).exists()]
    set_changed = bool(changed or removed or missing)  # also rewrite when an export is absent (new export added)

    day = read_at[:10]
    if set_changed:
        # only rewrite the big files when something moved: hourly rewrites of an
        # unchanged 25k-line file would put a new blob in git every hour forever
        latest = {"read_at": read_at, "count": len(records), "records": [r.to_dict() for r in records]}
        (root / "latest.json").write_text(json.dumps(latest, indent=1, sort_keys=True))
        write_csv(records, root / "latest.csv")
        write_litellm(records, root / "litellm.json", read_at)
        from tokenprice.chart import write_chart  # local import avoids a cycle

        write_chart(records, root / "spread.svg", read_at)
        with (root / "history" / f"{day}.jsonl").open("a") as f:
            for r in changed:
                f.write(json.dumps(r.to_dict(), sort_keys=True) + "\n")
            for r in removed:
                d = r.to_dict()
                d["removed"] = True
                d["read_at"] = read_at
                f.write(json.dumps(d, sort_keys=True) + "\n")

    sp = spread(records)
    if set_changed:
        (root / "spread.json").write_text(json.dumps({"read_at": read_at, "models": sp}, indent=1, sort_keys=True))
        mk = markup(records)
        (root / "markup.json").write_text(json.dumps({"read_at": read_at, "models": mk}, indent=1, sort_keys=True))
    write_moves(root, read_at)

    # tiny file for badges; shields.io times out on the full feed
    top = max(sp.items(), key=lambda kv: kv[1]["ratio"] or 0) if sp else None
    top_r = max(sp.items(), key=lambda kv: kv[1]["ratio_p90"] or 0) if sp else None
    last_change = read_at if set_changed else (json.loads((root / "summary.json").read_text()).get("read_at")
                                                if (root / "summary.json").exists() else read_at)
    summary = {
        "read_at": last_change,     # when the price set last changed
        "checked_at": read_at,      # when the scrapers last ran
        "records": len(records),
        "providers": len({r.provider for r in records}),
        "models": len({r.model for r in records}),
        "models_with_spread": len(sp),
        "top_spread_model": top[0] if top else None,
        "top_spread_ratio": top[1]["ratio"] if top else None,
        "top_spread_p90_model": top_r[0] if top_r else None,
        "top_spread_p90_ratio": top_r[1]["ratio_p90"] if top_r else None,
    }
    (root / "summary.json").write_text(json.dumps(summary, indent=1, sort_keys=True))
    return {"records": len(records), "changed": len(changed), "removed": len(removed),
            "models_with_spread": len(sp), "day": day}


def markup(records: list[Record]) -> dict:
    """Router and reseller prices over the first-party list price, per model.

    Only models with a `page`-provenance first-party record are included. Ratio
    1.0 means pass-through; above 1 is markup, below 1 is a discount. Blended basis.

    A seller row whose raw id carries a date suffix the lab page does not price
    (`openai/gpt-4o-2024-05-13` against a page that lists only `gpt-4o`) is a
    different product at its own launch price, not a markup: it is reported with
    `comparable: False` and left out of `off_list`.
    """
    first: dict[str, Record] = {}
    first_raw: set[str] = set()
    for r in records:
        if r.provenance != "page":
            continue
        first_raw.add(r.model_raw.split("/", 1)[-1].lower())
        if r.model not in first or blended(r) < blended(first[r.model]):
            first[r.model] = r  # cheapest first-party tier is the list price
    out: dict[str, dict] = {}
    for r in records:
        if r.provenance == "page" or r.model not in first:
            continue
        lp = blended(first[r.model])
        if lp <= 0:
            continue
        list_provider = first[r.model].provider
        entry = out.setdefault(r.model, {"list_provider": list_provider, "list_blended_per_m": round(lp, 4),
                                         "sellers": {}, "off_list": 0})
        ratio = round(blended(r) / lp, 3)
        raw_id = r.model_raw.split("/", 1)[-1].lower()
        dated = _DATED.search(raw_id) is not None and raw_id not in first_raw
        key = (r.provider, ratio, raw_id)
        if key not in entry["sellers"]:
            same_lab = r.provider in _LAB_ALIASES.get(list_provider, {list_provider})
            note = ("dated snapshot, lab page lists no price for this version" if dated
                    else _markup_note(ratio, same_lab))
            entry["sellers"][key] = {"provider": r.provider, "model_raw": r.model_raw,
                                     "blended_per_m": round(blended(r), 4), "over_list": ratio,
                                     "endpoints": 0, "comparable": not dated, "note": note}
        entry["sellers"][key]["endpoints"] += 1
    for v in out.values():
        v["sellers"] = sorted(v["sellers"].values(), key=lambda x: (x["over_list"], x["provider"]))
        v["off_list"] = sum(1 for s in v["sellers"]
                            if s["comparable"] and s["note"] in ("markup", "discount"))
    return out


_DATED = re.compile(r"-\d{4}-\d{2}-\d{2}$")
# Published multipliers. Lab tiers apply only when the seller is the lab itself;
# cloud regional surcharges apply to any reseller.
_LAB_TIERS = {0.5: "lab batch / flex tier (documented 0.5x)", 1.8: "lab priority tier (documented 1.8x)",
              2.0: "lab fast tier (documented 2x)", 2.5: "lab fast tier (documented 2.5x)",
              6.0: "lab ultrafast tier (documented 6x)"}
# Lab endpoints that appear under a different provider name on OpenRouter.
_LAB_ALIASES = {"google": {"google", "google-ai-studio", "google-vertex"}, "openai": {"openai"},
                "anthropic": {"anthropic"}}
_CLOUD_TIERS = {1.1: "regional / data-zone surcharge (documented 1.1x)",
                1.2: "regional deployment surcharge (documented 1.2x)"}


def _markup_note(ratio: float, same_provider: bool) -> str:
    if abs(ratio - 1.0) < 0.005:
        return "pass-through"
    tiers = {**_CLOUD_TIERS, **(_LAB_TIERS if same_provider else {})}
    for k, label in tiers.items():
        if abs(ratio - k) < 0.005:
            return label
    return "markup" if ratio > 1 else "discount"


def write_csv(records: list[Record], path: Path) -> None:
    """Flat file for spreadsheets and pandas. One row per listing."""
    import csv

    cols = ["provider", "model", "model_raw", "input_per_m", "output_per_m", "cached_input_per_m",
            "blended_per_m", "quantization", "context", "provenance", "source", "read_at"]
    with path.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(cols)
        for r in sorted(records, key=lambda r: (r.model, blended(r))):
            ex = r.extra or {}
            w.writerow([r.provider, r.model, r.model_raw, r.input_per_m, r.output_per_m,
                        "" if r.cached_input_per_m is None else r.cached_input_per_m,
                        round(blended(r), 6), ex.get("quantization") or "", r.context or "",
                        r.provenance, r.source, r.read_at])


def write_litellm(records: list[Record], path: Path, read_at: str) -> None:
    """LiteLLM `model_prices_and_context_window.json` shape, keyed `openrouter/<id>`.

    Uses the router's own listing (what a LiteLLM user pays through OpenRouter),
    per-token USD. Drop-in for `litellm.register_model(json.load(open(path)))`.
    """
    out: dict[str, dict] = {"_meta": {"source": "tokenprice", "read_at": read_at,
                                      "url": "https://github.com/SidScott1410/tokenprice"}}
    for r in records:
        if r.provider != "openrouter":
            continue
        entry = {
            "input_cost_per_token": round(r.input_per_m / 1e6, 12),
            "output_cost_per_token": round(r.output_per_m / 1e6, 12),
            "litellm_provider": "openrouter",
            "mode": "chat",
        }
        if r.cached_input_per_m is not None:
            entry["cache_read_input_token_cost"] = round(r.cached_input_per_m / 1e6, 12)
        if r.context:
            entry["max_input_tokens"] = r.context
        out[f"openrouter/{r.model_raw}"] = entry
    path.write_text(json.dumps(out, indent=1, sort_keys=True))


def moves(root: Path, days: int = 7, now: str | None = None) -> dict:
    """Price moves in the last `days`: per listing, first and last recorded price in the window."""
    from datetime import datetime, timedelta

    now_dt = datetime.strptime(now or now_iso(), "%Y-%m-%dT%H:%M:%SZ")
    since = (now_dt - timedelta(days=days)).strftime("%Y-%m-%d")
    first: dict[tuple, dict] = {}
    last: dict[tuple, dict] = {}
    removed: list[dict] = []
    for row in changes_since(since, root):
        k = (row["provider"], row["model_raw"], (row.get("extra") or {}).get("quantization"), row.get("context"))
        if row.get("removed"):
            removed.append(row)
            continue
        first.setdefault(k, row)
        last[k] = row
    cuts, rises, new = [], [], []
    for k, a in first.items():
        b = last[k]
        if a is b:
            new.append(b)  # first seen inside the window, never changed since
            continue
        pa = a["input_per_m"] + 3 * a["output_per_m"]
        pb = b["input_per_m"] + 3 * b["output_per_m"]
        if pb == pa or pa == 0:
            continue
        item = {"provider": b["provider"], "model_raw": b["model_raw"], "from": round(pa, 4), "to": round(pb, 4),
                "pct": round((pb - pa) / pa * 100, 1), "at": b["read_at"]}
        (cuts if pb < pa else rises).append(item)
    cuts.sort(key=lambda x: x["pct"])
    rises.sort(key=lambda x: -x["pct"])
    return {"since": since, "cuts": cuts, "rises": rises, "new": new, "removed": removed}


def write_moves(root: Path, read_at: str, days: int = 7) -> None:
    """MOVES.md: a human-readable digest of the last week, regenerated every run."""
    m = moves(root, days, read_at)
    sp = json.loads((root / "spread.json").read_text())["models"] if (root / "spread.json").exists() else {}
    top = sorted(sp.items(), key=lambda kv: -(kv[1].get("ratio_p90_p10") or 0))[:10]
    L = [f"# Price moves, last {days} days", "", f"Generated {read_at}. Blended = input + 3 x output, USD per M tokens.",
         f"Window starts {m['since']}. Source: [history/](history/).", ""]
    L += ["## Biggest cuts", "", "| provider | model | from | to | change |", "|---|---|---|---|---|"]
    L += [f"| {x['provider']} | {x['model_raw']} | {x['from']} | {x['to']} | {x['pct']}% |" for x in m["cuts"][:15]] or ["| (none) | | | | |"]
    L += ["", "## Biggest rises", "", "| provider | model | from | to | change |", "|---|---|---|---|---|"]
    L += [f"| {x['provider']} | {x['model_raw']} | {x['from']} | {x['to']} | +{x['pct']}% |" for x in m["rises"][:15]] or ["| (none) | | | | |"]
    L += ["", f"## New listings ({len(m['new'])})", ""]
    L += [f"- {x['provider']}: {x['model_raw']} at {round(x['input_per_m'] + 3 * x['output_per_m'], 4)}" for x in m["new"][:30]] or ["(none)"]
    L += ["", f"## Removed listings ({len(m['removed'])})", ""]
    L += [f"- {x['provider']}: {x['model_raw']}" for x in m["removed"][:30]] or ["(none)"]
    L += ["", "## Widest pack spread right now (p90 / p10 across providers)", "",
          "| model | providers | p10 | median | p90 | p90/p10 |", "|---|---|---|---|---|---|"]
    L += [f"| {k} | {v['n']} | {v['p10_blended_per_m']} | {v['median_blended_per_m']} | {v['p90_blended_per_m']} | {v['ratio_p90_p10']}x |"
          for k, v in top]
    (root / "MOVES.md").write_text("\n".join(L) + "\n")



def changes_since(day: str, root: Path = ROOT) -> list[dict]:
    """Every history line on or after YYYY-MM-DD, oldest first."""
    out: list[dict] = []
    for d in history_days(root):
        if d < day:
            continue
        with (root / "history" / f"{d}.jsonl").open() as f:
            out.extend(json.loads(line) for line in f if line.strip())
    return out


def _key(r: Record) -> tuple:
    # a provider can list one model several times (quantization, context tier);
    # keying on provider+model alone made those pairs flip every run and bloat history
    ex = r.extra or {}
    return (r.provider, r.model_raw, ex.get("quantization"), r.context)


def _price_tuple(r: Record) -> tuple:
    return (r.input_per_m, r.output_per_m, r.cached_input_per_m)


def load_latest(root: Path = ROOT) -> list[Record]:
    p = root / "latest.json"
    if not p.exists():
        return []
    return [Record.from_dict(d) for d in json.loads(p.read_text())["records"]]


def blended(r: Record) -> float:
    """input + 3 * output per M. A fixed ranking convention, stated wherever quoted."""
    return r.input_per_m + 3 * r.output_per_m


def spread(records: list[Record]) -> dict:
    """For each model served by 2+ distinct providers, the price dispersion across providers.

    Each provider is collapsed to its cheapest listing first, so a provider's own
    tiers (OpenAI priority/flex, say) do not register as a cross-provider spread.
    The router's own listing (provider "openrouter") is excluded, since it is a
    price for the same endpoints.

    ratio      = max / min across providers. Sensitive to one premium outlier.
    ratio_p90  = 90th percentile / min. Robust to a premium outlier, not to a cheap one.
    ratio_p90_p10 = p90 / p10. Trims one outlier at each end; the pack spread.
    median_x   = median / min. What a typical provider charges over the floor.
    """
    by: dict[str, dict[str, tuple[float, Record]]] = defaultdict(dict)
    for r in records:
        if r.provider == "openrouter":
            continue
        b = blended(r)
        cur = by[r.model].get(r.provider)
        if cur is None or b < cur[0]:
            by[r.model][r.provider] = (b, r)
    out = {}
    for model, per_provider in by.items():
        if len(per_provider) < 2:
            continue
        rows = sorted(per_provider.values(), key=lambda t: t[0])
        prices = [b for b, _ in rows]
        lo, hi = rows[0], rows[-1]
        n = len(prices)
        med = prices[n // 2] if n % 2 else (prices[n // 2 - 1] + prices[n // 2]) / 2
        p90 = prices[min(n - 1, int(round(0.9 * (n - 1))))]
        p10 = prices[max(0, int(round(0.1 * (n - 1))))]
        out[model] = {
            "n": n,
            "min_blended_per_m": round(lo[0], 4),
            "p10_blended_per_m": round(p10, 4),
            "median_blended_per_m": round(med, 4),
            "p90_blended_per_m": round(p90, 4),
            "max_blended_per_m": round(hi[0], 4),
            "ratio": round(hi[0] / lo[0], 2) if lo[0] > 0 else None,
            "ratio_p90": round(p90 / lo[0], 2) if lo[0] > 0 else None,
            "ratio_p90_p10": round(p90 / p10, 2) if p10 > 0 else None,  # trims one outlier at each end
            "median_x": round(med / lo[0], 2) if lo[0] > 0 else None,
            "cheapest": lo[1].provider,
            "dearest": hi[1].provider,
        }
    return out


def history_days(root: Path = ROOT) -> list[str]:
    h = root / "history"
    return sorted(p.stem for p in h.glob("*.jsonl")) if h.exists() else []


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
