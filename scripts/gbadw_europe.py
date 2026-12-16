"""
KRIBBL — Volet Europe du pipeline GBADW (TED, tous pays hors France et Espagne)

Appelé par gbadw_pipeline.py après les volets France et Espagne. Même logique, mêmes colonnes :
  1. TED : avis encore ouverts (scope ACTIVE) publiés dans les EU_LOOKBACK_DAYS derniers jours,
     CPV d'architecture et de conception. La France (fichier France) et l'Espagne (fichier Espagne)
     sont retirées pour éviter les doublons.
  2. Préfiltre : le même que pour la France (date limite, mission de conception, secteurs, typologies),
     appliqué sur le titre traduit en français par TED.
  3. Leman : même analyse que pour la France, avec une consigne en plus : signaler les exigences
     locales bloquantes (licence d'architecte du pays, langue imposée, chiffre d'affaires minimum...).
     Les avis déjà analysés sont repris du cache data/eu_cache.json (conservé entre deux runs par
     le cache GitHub), pour ne payer l'analyse qu'une fois.
  4. Sorties : data/europe/gbadw_feed.csv, gbadw_prefiltered.csv, gbadw_rundown.md.
     Pas d'envoi vers Supabase : le volet Europe reste dans le rundown.

Variables d'environnement :
  EU_LOOKBACK_DAYS  fenêtre de publication TED (défaut 60 jours)
  EU_MAX_LEMAN      nouveaux avis analysés par Leman par run (défaut 150)
"""

import json
import os

import pandas as pd

import gbadw_profile as P

EU_LOOKBACK_DAYS = int(os.environ.get("EU_LOOKBACK_DAYS", "60"))
EU_MAX_LEMAN = int(os.environ.get("EU_MAX_LEMAN", "150"))

# CPV de conception d'architecture uniquement (l'ingénierie, l'AMO et l'inspection restent dans le volet France)
EU_CPVS = [
    "71000000", "71200000", "71210000", "71220000", "71221000", "71222000",
    "71223000", "71230000", "71240000", "71241000", "71242000", "71250000",
    "71251000", "71400000", "71410000", "71420000",
]
EXCLUDED_COUNTRIES = {"FRA", "ESP"}   # déjà couverts par les fichiers France et Espagne

COUNTRY_NAMES = {
    "AUT": "Austria", "BEL": "Belgium", "BGR": "Bulgaria", "HRV": "Croatia", "CYP": "Cyprus",
    "CZE": "Czechia", "DNK": "Denmark", "EST": "Estonia", "FIN": "Finland", "FRA": "France",
    "DEU": "Germany", "GRC": "Greece", "HUN": "Hungary", "IRL": "Ireland", "ITA": "Italy",
    "LVA": "Latvia", "LTU": "Lithuania", "LUX": "Luxembourg", "MLT": "Malta", "NLD": "Netherlands",
    "POL": "Poland", "PRT": "Portugal", "ROU": "Romania", "SVK": "Slovakia", "SVN": "Slovenia",
    "ESP": "Spain", "SWE": "Sweden", "NOR": "Norway", "ISL": "Iceland", "LIE": "Liechtenstein",
    "CHE": "Switzerland", "GBR": "United Kingdom", "MKD": "North Macedonia", "SRB": "Serbia",
    "MNE": "Montenegro", "ALB": "Albania", "UKR": "Ukraine", "MDA": "Moldova", "GEO": "Georgia",
    "TUR": "Türkiye", "BIH": "Bosnia and Herzegovina", "XKX": "Kosovo",
}

EU_NOTE = """

=== VOLET EUROPE (consigne prioritaire) ===
Cet avis est publié hors de France, pays de l'acheteur : {country}.
Ignore les règles d'éligibilité propres à la France. Juge l'intérêt de l'avis pour l'agence
(typologie, taille, références demandées) comme pour un avis français.
Dans blocking_points, signale toujours les exigences locales qui pourraient bloquer une agence espagnole :
inscription ou licence d'architecte dans le pays, langue de réponse imposée, chiffre d'affaires minimum,
présence ou bureau local, assurance locale. Si l'avis ne précise rien, ne l'invente pas.
"""


def clean_title(title):
    """Les titres TED sont du type « Pays – Catégorie – Titre » : on garde le titre."""
    parts = [s.strip() for s in str(title or "").split(" – ")]
    return " – ".join(parts[2:]) if len(parts) >= 3 else str(title or "")


def _log(G, msg=""):
    G.log(msg)


def country_code(row):
    raw = str(row.get("_country_raw") or "").upper()
    return raw.split(" | ")[0].strip()


def fetch(G):
    since = (G.TODAY - pd.Timedelta(days=EU_LOOKBACK_DAYS)).strftime("%Y%m%d")
    cpv_clause = f"classification-cpv IN ({' '.join(EU_CPVS)})"
    return G.ted_run([
        f"{cpv_clause} AND publication-date>={since} AND NOT buyer-country IN (FRA ESP)",
        f"{cpv_clause} AND publication-date>={since}",
    ], "TED Europe (architecture)", max_pages=40)


def to_rows(G, notices):
    """Réutilise ted_to_rows (europe=True pour garder tous les pays), puis remet la piste à « europe »."""
    by_pub = {n.get("publication-number", ""): n for n in notices}
    rows = []
    for r in G.ted_to_rows(notices, europe=True):
        n = by_pub.get(r["publication_number"], {})
        raw = G.ted_text(n.get("buyer-country"))
        codes = {c.strip().upper() for c in raw.split(" | ") if c.strip()}
        if not codes or codes & EXCLUDED_COUNTRIES:
            continue
        code = sorted(codes)[0]
        r["track"] = "europe"
        r["_country_raw"] = raw
        r["country"] = COUNTRY_NAMES.get(code, code)
        # titre en français pour le préfiltre (mots-clés français), titre anglais pour le rundown
        r["title_fr_ted"] = r["title"]
        r["title_en_ted"] = G.ted_text(n.get("notice-title"), langs=("eng", "ENG", "en", "fra", "FRA", "fr"))
        rows.append(r)
    return rows


def cache_load(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def cache_save(path, df, known):
    out = dict(known)
    for _, r in df.iterrows():
        if r.get("verdict") in (None, "", "ERROR") or not r.get("analysed", True):
            continue
        out[str(r["publication_number"])] = {f: (None if pd.isna(r.get(f)) else r.get(f))
                                             for f in r.index if f not in ("full_text",)}
    # on oublie les avis dont la date limite est passée
    keep = {}
    for k, v in out.items():
        d = v.get("deadline")
        try:
            if d and d != "PAST" and pd.to_datetime(d).date() < pd.Timestamp.today().date():
                continue
        except Exception:
            pass
        keep[k] = v
    with open(path, "w", encoding="utf-8") as f:
        json.dump(keep, f, ensure_ascii=False, default=str)


def write_rundown_eu(G, df, out_md):
    shown = df.copy()
    shown["title"] = shown.apply(
        lambda r: f"[{r.get('country') or '?'}] {clean_title(r.get('title_en_ted') or r['title'])}", axis=1)
    old = G.RUNDOWN_MD
    G.RUNDOWN_MD = out_md
    try:
        G.write_rundown(shown)
    finally:
        G.RUNDOWN_MD = old
    try:
        with open(out_md, encoding="utf-8") as f:
            text = f.read()
        text = text.replace("Architecture tenders in France", "Architecture tenders in Europe (excluding France and Spain)", 1)
        text = text.replace("_No relevant live notice found today._", "_No relevant live notice found in Europe today._")
        with open(out_md, "w", encoding="utf-8") as f:
            f.write(text)
    except Exception:
        pass


def run(G, args):
    out_dir = os.path.join(G.DATA_DIR, "europe")
    os.makedirs(out_dir, exist_ok=True)
    cache_path = os.path.join(G.DATA_DIR, "eu_cache.json")
    out_md = os.path.join(out_dir, "gbadw_rundown.md")

    _log(G, "\n====================================")
    _log(G, f"VOLET EUROPE (TED hors France et Espagne) — {G.TODAY}")
    _log(G, "====================================")

    rows = to_rows(G, fetch(G))
    _log(G, f"Europe : {len(rows)} avis bruts hors France et Espagne")

    # En Europe, tous les CPV de conception d'architecture (dont les concours, 7123) valent mission d'architecte
    original_arch = P.ARCHITECTURE_CPV_PREFIXES
    P.ARCHITECTURE_CPV_PREFIXES = tuple(original_arch) + ("712",)
    kept, reasons = [], {}
    for r in G.dedupe(rows):
        r["title"] = r["title_fr_ted"] or r["title"]
        ok, why, sector, score, matched, ctype = G.prefilter(r)
        reasons[why] = reasons.get(why, 0) + 1
        if ok:
            r.update({"sector": sector, "prefilter_score": score, "keywords": matched, "contract_type": ctype})
            kept.append(r)
    P.ARCHITECTURE_CPV_PREFIXES = original_arch
    _log(G, "Préfiltre Europe :")
    for k, v in sorted(reasons.items(), key=lambda x: -x[1]):
        _log(G, f"  {v:>5}  {k}")

    if not kept:
        _log(G, "Europe : aucun avis retenu.")
        write_rundown_eu(G, pd.DataFrame(columns=["title", "verdict", "deadline", "country"]), out_md)
        return
    pd.DataFrame(kept).drop(columns=["full_text"], errors="ignore").to_csv(
        os.path.join(out_dir, "gbadw_prefiltered.csv"), index=False, encoding="utf-8-sig")

    known = {} if (args.no_cache or args.no_ai) else cache_load(cache_path)
    first_run = not known
    done, todo = [], []
    for r in kept:
        c = known.get(str(r["publication_number"]))
        if c and c.get("verdict") and c.get("verdict") != "ERROR":
            merged = dict(r)
            for f in G.ANALYSIS_FIELDS + ["first_seen"]:
                merged[f] = c.get(f)
            merged["analysed"] = True
            done.append(merged)
        else:
            todo.append(r)
    todo.sort(key=lambda r: (0 if r["sector"] in P.CORE_SECTORS + P.SPECIAL_TRACKS else 1, -r["prefilter_score"]))
    skipped = todo[EU_MAX_LEMAN:]
    todo = todo[:EU_MAX_LEMAN]
    _log(G, f"Europe : {len(done)} repris du cache, {len(todo)} nouveaux à analyser"
         + (f", {len(skipped)} reportés au prochain run (plafond {EU_MAX_LEMAN})" if skipped else ""))

    if args.no_ai:
        for r in todo:
            r.update({"verdict": "MAYBE", "typology": r["sector"],
                      "fit": "CORE" if r["sector"] in P.CORE_SECTORS + P.SPECIAL_TRACKS else "PARTNER"})
        analysed = todo
    elif todo:
        original_prompt = G.leman_prompt
        G.leman_prompt = lambda row: original_prompt(row) + EU_NOTE.format(country=row.get("country") or "?")
        try:
            analysed = G.leman_run(todo, os.environ.get("LEMAN_MODEL", "gpt-4o"),
                                   os.environ.get("LEMAN_MODEL_LIGHT", "gpt-4o-mini"))
        finally:
            G.leman_prompt = original_prompt
        analysed = [r for r in analysed if r.get("analysed")] or analysed
    else:
        analysed = []
    for r in analysed:
        r["first_seen"] = str(G.TODAY)

    df = pd.DataFrame(done + analysed)
    for col in G.ANALYSIS_FIELDS + ["first_seen", "buyer_profile_uri", "dce_url", "country", "title_en_ted"]:
        if col not in df.columns:
            df[col] = None
    df["is_new"] = (df["first_seen"].astype(str) == str(G.TODAY)) & (not first_run)
    df["relevance_score"] = pd.to_numeric(df["relevance_score"], errors="coerce").fillna(50)
    df["final_score"] = (df["relevance_score"]
                         + df["verdict"].map({"GO": 20, "MAYBE": 5}).fillna(0)
                         - (df["fit"] == "PARTNER") * 15
                         - (df["contract_type"] == "DESIGN_BUILD") * 40).clip(0, 100).round().astype(int)
    df = df.sort_values(["final_score"], ascending=False)

    df.drop(columns=["full_text"], errors="ignore").to_csv(
        os.path.join(out_dir, "gbadw_feed.csv"), index=False, encoding="utf-8-sig")
    _log(G, f"Europe verdicts : {df['verdict'].value_counts().to_dict()}")
    _log(G, f"Europe pays : {df['country'].value_counts().head(15).to_dict()}")

    write_rundown_eu(G, df, out_md)
    if not args.no_ai:
        try:
            cache_save(cache_path, df, known)
        except Exception as e:
            _log(G, f"Europe : cache non enregistré ({e})")
    _log(G, "Volet Europe terminé.")
