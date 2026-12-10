"""
Pricewise - synthetic competitor prices and cross-elasticity, for SKUs sold in the last 30 days.
Competitor prices are generated from our own data; real web prices are used only as a reference.

Outputs (Competitor/outputs/)
  real_competitor_prices_{US,CA}.csv  REFERENCE (input). Real HP / Dell / ASUS / Acer / MSI prices from retailer and
                                      brand websites, with URL.
  competitors_{US,CA}.csv             3 competitors per SKU (cheaper / similar / pricier) and their price in
                                      5 week types (ordinary, Black Friday, Cyber Monday, Christmas, New Year).
  cross_elasticity_{US,CA}.csv        gamma per SKU.
  checks/                             price_ratios, lenovo_event_discounts, reference_comparison, market_shares.

Method
  1. Ordinary price = our reference price R x ratio.
     ratio = median of (real price / R) over the real offers that fall in the band, per Segment x Type and band:
     cheaper 0.80-0.95, similar 0.95-1.05, pricier 1.05-1.25 (no real offer in a cell -> the country's median).
  2. Name = the real model of the same Segment x Type whose price is closest (reference model; brand from it).
  3. Event price = ordinary price x (1 - d), d = median Lenovo discount in that event for that Segment x Type
     (event-week price vs the SKU's previous 6 normal weeks; < 20 observations -> the Segment's median).
  4. gamma = |own elasticity| x competitor share / (1 - Lenovo share)   (logit demand, Berry 1994)
     competitor share = market share of the brands competing in the Segment
     (business: Dell + HP; consumer: Dell + HP + ASUS + Acer).
  In the demand model: units x (competitor index / usual competitor index for that week)^gamma; = 1 by default.

Usage: python Competitor/src/competitor.py
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]                    # PriceWise/
OUT = ROOT / "Competitor" / "outputs"
CHECKS = OUT / "checks"
sys.path.insert(0, str(ROOT / "Elasticity" / "src"))
import elasticity_seasonality as es  # noqa: E402

REF = ROOT / "Reference Price" / "refprice_hierarchical" / "reference_price_{}.csv"
ELAS = ROOT / "Elasticity" / "outputs" / "elasticity" / "elasticity_{}_iqr_final.csv"
COUNTRIES = ["US", "CA"]
SCEN = {"ordinary": "price_ordinary", "Black Friday week": "price_black_friday",
        "Cyber Monday week": "price_cyber_monday", "Christmas week": "price_christmas",
        "New Year week": "price_new_year"}
SLOTS = {"cheaper": (0.80, 0.95), "similar": (0.95, 1.05), "pricier": (1.05, 1.25)}
MIN_OBS = 20
SEGMENT_RIVALS = {"Enterprise": ["Dell", "HP"], "Personal": ["Dell", "HP", "ASUS", "Acer"]}
SHARES = {   # % of desktop + notebook units
    "US": ({"Dell": 25.0, "HP": 20.5, "Lenovo": 20.0, "Apple": 16.9, "Acer": 5.7, "ASUS": 4.0},
           "Omdia PC Market Pulse, US desktop+notebook shipments, 1Q26; ASUS not listed - 'Others' 12% split over 3 brands"),
    "CA": ({"Lenovo": 24.4, "HP": 19.1, "Dell": 13.6, "Apple": 9.9, "ASUS": 7.4, "Acer": 6.4},
           "IDC worldwide traditional PC shipments, 2Q26 (proxy, no Canada split); Acer not listed - 'Others' 25.6% split over 4 brands"),
}


def price_ratios(country, sk, ords):
    """median real price / R per Segment x Type x band, from every (SKU, real offer) pair inside the band."""
    rows = []
    for s in sk.itertuples():
        c = ords[(ords.segment == s.segment) & (ords.product_type == s.product_type)]
        r = c.observed_price / s.reference_price
        for slot, (lo, hi) in SLOTS.items():
            rows += [{"segment": s.segment, "product_type": s.product_type, "slot": slot, "ratio": x}
                     for x in r[(r >= lo) & (r < hi)]]
    r = pd.DataFrame(rows)
    cell = r.groupby(["segment", "product_type", "slot"]).ratio.agg(ratio="median", n_pairs="size").reset_index()
    full = pd.MultiIndex.from_product([sk.segment.unique(), sk.product_type.unique(), list(SLOTS)],
                                      names=["segment", "product_type", "slot"]).to_frame(index=False)
    full = full.merge(sk[["segment", "product_type"]].drop_duplicates()).merge(cell, how="left")
    fallback = r.groupby("slot").ratio.median()
    full["source"] = np.where(full.ratio.notna(), "cell median", "country median (no real offer in band)")
    full["ratio"] = full.ratio.fillna(full.slot.map(fallback)).round(3)
    full["n_pairs"] = full.n_pairs.fillna(0).astype(int)
    return full.assign(country=country)


def lenovo_event_discounts(country):
    """d = 1 - event-week price / median price of the SKU's previous 6 normal weeks (>= 2 of them)."""
    d, _, _ = es.load_panel(country)
    flags = {}
    for y in range(d.ow.dt.year.min(), d.ow.dt.year.max() + 1):
        for ev, w in es.event_weeks(y).items():
            for x in (w if isinstance(w, list) else [w]):
                flags[x] = ev
    out = []
    for w, ev in flags.items():
        if ev not in SCEN:
            continue
        pre = [w - pd.Timedelta(weeks=k) for k in range(1, 7) if w - pd.Timedelta(weeks=k) not in flags]
        normal = d[d.ow.isin(pre)].groupby("sku")["price"].agg(["median", "size"])
        e = d[d.ow == w].set_index("sku")[["price", "segment", "product_type"]].join(normal, how="inner")
        e = e[e["size"] >= 2]
        out.append(pd.DataFrame({"segment": e.segment, "product_type": e.product_type, "event": ev,
                                 "d": (1 - e.price / e["median"]).clip(lower=0)}))
    d = pd.concat(out, ignore_index=True)
    cell = d.groupby(["segment", "product_type", "event"]).d.agg(discount="median", n="size").reset_index()
    seg = d.groupby(["segment", "event"]).d.median().rename("segment_discount").reset_index()
    cell = cell.merge(seg, on=["segment", "event"])
    cell["used"] = np.where(cell.n >= MIN_OBS, cell.discount, cell.segment_discount).round(4)
    return cell.assign(country=country)


def build(country, sk, real):
    ords = real[(real.market == country) & (real.scenario == "Ordinary Week")]
    ratios = price_ratios(country, sk, ords)
    disc = lenovo_event_discounts(country)
    m = sk.merge(pd.DataFrame({"competitor": list(SLOTS)}), how="cross").merge(
        ratios.rename(columns={"slot": "competitor"})[["segment", "product_type", "competitor", "ratio"]])
    m["price_ordinary"] = (m.reference_price * m.ratio).round(2)
    refs = []
    for r in m.itertuples():     # reference model = real model of the cell closest in price (a different one per slot)
        c = ords[(ords.segment == r.segment) & (ords.product_type == r.product_type)]
        used = {x["reference_model"] for x in refs[-2:] if x["sku"] == r.sku}
        c = c[~c.competitor_model.isin(used)] if (~c.competitor_model.isin(used)).any() else c
        b = c.loc[np.log(c.observed_price / r.price_ordinary).abs().idxmin()]
        refs.append({"sku": r.sku, "reference_model": b.competitor_model, "brand": b.brand,
                     "reference_price_web": b.observed_price, "reference_url": b.price_source_url})
    m = pd.concat([m.reset_index(drop=True), pd.DataFrame(refs).drop(columns="sku")], axis=1)
    for ev, col in list(SCEN.items())[1:]:
        dd = disc[disc.event == ev].set_index(["segment", "product_type"]).used
        m[col] = (m.price_ordinary * (1 - m.set_index(["segment", "product_type"]).index.map(dd).to_numpy())).round(2)
    m["competitor"] = pd.Categorical(m.competitor, list(SLOTS))
    cols = ["sku", "product_name", "segment", "product_type", "reference_price", "competitor", "ratio",
            "reference_model", "brand", *SCEN.values(), "reference_price_web", "reference_url"]
    m = m.sort_values(["sku", "competitor"])[cols].rename(columns={"reference_price": "our_reference_price",
                                                                    "ratio": "price_ratio"})
    return m, ratios, disc


def gamma(country, sk):
    shares, _ = SHARES[country]
    g = sk[["sku", "segment", "elasticity"]].copy()
    g["competitor_brands"] = g.segment.map(lambda s: ";".join(SEGMENT_RIVALS[s]))
    g["competitor_share"] = g.segment.map(lambda s: sum(shares[b] for b in SEGMENT_RIVALS[s]) / 100).round(4)
    g["lenovo_share"] = shares["Lenovo"] / 100
    g["gamma"] = (g.elasticity.abs() * g.competitor_share / (1 - g.lenovo_share)).round(3)
    return g


def main():
    CHECKS.mkdir(parents=True, exist_ok=True)
    real = pd.concat([pd.read_csv(OUT / f"real_competitor_prices_{c}.csv") for c in COUNTRIES], ignore_index=True)
    allr, alld, comp, shares = [], [], [], []
    for c in COUNTRIES:
        sk = (pd.read_csv(str(REF).format(c))[["sku", "segment", "product_type", "reference_price"]]
              .merge(pd.read_csv(str(ELAS).format(c))[["sku", "product_name", "elasticity"]], on="sku", how="left"))
        m, ratios, disc = build(c, sk, real)
        m.to_csv(OUT / f"competitors_{c}.csv", index=False)
        g = gamma(c, sk)
        g.to_csv(OUT / f"cross_elasticity_{c}.csv", index=False)
        allr.append(ratios)
        alld.append(disc)
        shares += [{"country": c, "brand": b, "share_pct": v, "source": SHARES[c][1]} for b, v in SHARES[c][0].items()]
        # reference comparison: synthetic vs real (ordinary price of the reference model; event discounts)
        ev_real = real[(real.market == c) & real.pair_id.notna()]
        for pid, gp in ev_real.groupby("pair_id"):
            base = gp[gp.scenario == "Ordinary Week"]
            for e in gp[gp.scenario != "Ordinary Week"].itertuples():
                if len(base):
                    comp.append({"country": c, "segment": e.segment, "product_type": e.product_type, "what": f"{e.scenario} discount",
                                 "real": round(1 - e.observed_price / base.observed_price.iloc[0], 3)})
        for (seg, pt), gg in m.groupby(["segment", "product_type"], observed=True):
            comp.append({"country": c, "segment": seg, "product_type": pt, "what": "synthetic Black Friday discount",
                         "synthetic": round(1 - gg.price_black_friday.iloc[0] / gg.price_ordinary.iloc[0], 3)})
            comp.append({"country": c, "segment": seg, "product_type": pt, "what": "synthetic / reference-model price (median)",
                         "synthetic": round((gg.price_ordinary / gg.reference_price_web).median(), 3)})
        print(f"{c}: {m.sku.nunique()} SKUs | gamma median {g.gamma.median():.2f} "
              f"(Enterprise {g[g.segment == 'Enterprise'].gamma.median():.2f}, Personal {g[g.segment == 'Personal'].gamma.median():.2f})")
    pd.concat(allr)[["country", "segment", "product_type", "slot", "ratio", "n_pairs", "source"]].to_csv(CHECKS / "price_ratios.csv", index=False)
    pd.concat(alld)[["country", "segment", "product_type", "event", "n", "discount", "segment_discount", "used"]].to_csv(
        CHECKS / "lenovo_event_discounts.csv", index=False)
    pd.DataFrame(comp).to_csv(CHECKS / "reference_comparison.csv", index=False)
    pd.DataFrame(shares).to_csv(CHECKS / "market_shares.csv", index=False)


if __name__ == "__main__":
    main()
