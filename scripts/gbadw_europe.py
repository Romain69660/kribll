"""
KRIBBL — Volet Europe du pipeline GBADW (TED, tous pays hors France et Espagne)

Appelé par gbadw_pipeline.py après les volets France et Espagne. Même logique, mêmes colonnes :
  1. TED : avis de mise en concurrence seulement (cn-standard, cn-social, cn-desg : pas d'attribution
     ni de préinformation), publiés dans les EU_LOOKBACK_DAYS derniers jours, CPV d'architecture.
     La France (fichier France) et l'Espagne (fichier Espagne) sont retirées pour éviter les doublons.
  2. Préfiltre : le même que pour la France (date limite, mission de conception, secteurs, typologies),
     appliqué sur le titre traduit en français par TED. En plus, une typologie est reconnue sur le titre
     d'origine (mots-clés multilingues : Bahnhof, szpital, airport...), et les marchés de travaux
     (catégorie TED « ... construction work ») sont classés en conception-réalisation.
  3. Leman : même analyse que pour la France, avec une consigne en plus : signaler les exigences
     locales bloquantes (licence d'architecte du pays, langue imposée, chiffre d'affaires minimum...).
     Les avis déjà analysés sont repris du cache data/eu_cache.json (conservé entre deux runs par
     le cache GitHub), pour ne payer l'analyse qu'une fois.
     Filet de sécurité : Leman ne peut pas dire « non » à un projet de bâtiment ni à un concours.
     Seuls restent en « non » les avis clairement hors bâtiment (routes, ponts, réseaux, lots techniques
     seuls, contrôle de chantier, énergie...). Les concours ne sont jamais écartés par le préfiltre.
  4. Sorties : data/europe/gbadw_feed.csv, gbadw_prefiltered.csv, gbadw_rundown.md,
     gbadw_rejected.csv (tous les avis écartés par le préfiltre, avec la raison, pour relecture).
     Pas d'envoi vers Supabase : le volet Europe reste dans le rundown.

Variables d'environnement :
  EU_LOOKBACK_DAYS  fenêtre de publication TED (défaut 30 jours)
  EU_MAX_LEMAN      nouveaux avis analysés par Leman par run (défaut 300)
"""

import json
import os

import pandas as pd

import gbadw_profile as P

EU_LOOKBACK_DAYS = int(os.environ.get("EU_LOOKBACK_DAYS", "30"))
EU_MAX_LEMAN = int(os.environ.get("EU_MAX_LEMAN", "300"))

# CPV de conception d'architecture uniquement (l'ingénierie, l'AMO et l'inspection restent dans le volet France)
EU_CPVS = [
    "71000000", "71200000", "71210000", "71220000", "71221000", "71222000",
    "71223000", "71230000", "71240000", "71241000", "71242000", "71250000",
    "71251000", "71400000", "71410000", "71420000",
]
EXCLUDED_COUNTRIES = {"FRA", "ESP"}   # déjà couverts par les fichiers France et Espagne

# Avis de mise en concurrence uniquement (eForms) : avis de marché, régime assoupli, concours
EU_NOTICE_TYPES = "notice-type IN (cn-standard cn-social cn-desg)"

# Typologies reconnues sur le titre d'origine (toutes langues, texte normalisé sans accents).
# Ordre = priorité : les secteurs coeur de métier d'abord.
EU_TYPOLOGY_TERMS = {
    "TRANSPORT": [
        "railway station", "train station", "rail station", "metro station", "bus station", "bus terminal",
        "railway", "airport", "terminal building", "transport hub", "mobility hub",
        "bahnhof", "busbahnhof", "hauptbahnhof", "s bahn", "u bahn", "flughafen",
        "treinstation", "spoorstation", "stationsgebied", "stationsomgeving", "spoorweg", "luchthaven", "dworzec", "lotnisko", "port lotniczy",
        "stazione", "aeroporto", "estacao", "jernbanestasjon", "jarnvagsstation", "lufthavn", "flygplats",
        "nadrazi", "letiste", "kolodvor", "zracna luka", "gelezinkelio", "oro uost", "tram", "metro",
    ],
    "MAINTENANCE": [
        "depot", "maintenance centre", "maintenance center", "maintenance facility", "maintenance base",
        "centre d entretien", "centre d exploitation", "centro di manutenzione", "onderhoudscentrum",
        "betriebshof", "autobahnmeisterei", "strassenmeisterei", "bauhof", "werkstattgebaude",
        "zajezdnia", "baza obslugi", "logistics centre", "logistics center", "logistikcenter",
        "logistikzentrum", "lager og logistik", "warehouse", "industrial building",
    ],
    "HEALTH": [
        "hospital", "klinikum", "klinik", "krankenhaus", "szpital", "ospedale", "ziekenhuis", "sygehus",
        "sjukhus", "sykehus", "nemocnic", "bolnic", "ligonin", "spital", "hopital", "clinic", "psychiatr",
        "nursing home", "care home", "pflegeheim", "seniorenheim", "health centre", "health center",
        "gesundheitszentrum", "medical centre", "poliklinik", "rehabilit", "maregelvollzug", "massregelvollzug",
        "dermatolog",
    ],
    "EDUCATION": [
        "school", "schule", "schul", "kita", "kindertages", "kindergarten", "creche", "szkol", "przedszkol",
        "scuola", "skole", "skola", "universit", "campus", "hochschule", "gymnasium", "mokykl", "darzel",
        "vrtic", "osnovne skole", "lycee", "polo didattico", "school building", "business school",
    ],
    "HOUSING": [
        "housing", "residential", "wohnanlage", "wohnungsbau", "wohnungen", "mieszkan", "woning",
        "bolig", "bostad", "alloggi", "dwelling", "apartments",
    ],
    "SPORT": [
        "sport", "swimming", "schwimm", "hallenbad", "sportbad", "stadium", "stadion", "arena",
        "basen", "plywal", "zwembad", "turnhalle", "sporthalle", "dreifeld",
    ],
    "CULTURE": [
        "museum", "muzeum", "museo", "theatre", "theater", "teatr", "teatro", "library", "bibliothek",
        "bibliotek", "biblioteca", "concert", "kultur", "cultural", "kreativn", "community building",
    ],
    "PUBLIC_OFFICES": [
        "town hall", "city hall", "rathaus", "office building", "burogebaude", "verwaltung", "administrat",
        "administracin", "police", "polizei", "politie", "fire station", "feuerwache", "feuerwehr", "brandweer", "remiza", "courthouse", "gericht", "ministry", "headquarters",
        "zentrale", "siedziba", "komenda", "kpp",
    ],
    "HERITAGE": [
        "restoration", "restaurat", "restaurier", "restauro", "heritage", "denkmal", "historic", "zabytk", "castle", "schloss", "chateau", "monument",
    ],
    "URBAN_LANDSCAPE": [
        "masterplan", "urban", "urbanist", "landscape", "freianlagen", "freiraum", "public space",
        "stadtebau", "park",
    ],
    "COMMERCE_TOURISM": ["hotel", "tourism", "touris", "market hall", "shopping", "retail"],
}

# Mots courts comptés en mot entier ; tous les autres en début de mot (Kindertagesstätte, szkoły...)
WHOLE_WORD = {"kita", "tram", "metro", "park", "arena", "kpp", "basen", "kultur"}
EU_TYPOLOGY_PATTERNS = {typo: [t if t in WHOLE_WORD else t + "*" for t in terms]
                        for typo, terms in EU_TYPOLOGY_TERMS.items()}

# Catégorie TED d'un marché de travaux (deuxième partie du titre anglais)
WORKS_CATEGORY = ("construction work", "works for", "building work", "construction of", "building construction")


# Concours d'architecture (toutes langues) : jamais écartés
CONTEST_TERMS = [
    "concours d architecture*", "concours de projet*", "concours restreint*", "concours ouvert*", "concours d idees*",
    "wettbewerb*", "concorso di progettazione*", "concorso di idee*", "bando di concorso*", "concorso internazionale*",
    "concurso de concecao*", "concurso de ideias*", "concurso de projeto*", "concurso de arquitectura*",
    "concurso de arquitetura*", "concurso publico internacional de concecao*", "konkurs architektoniczny*",
    "konkurs na opracowanie koncepcji*", "projektni natjecaj*", "arhitektonski natjecaj*", "prijsvraag*",
    "design contest*", "design competition*", "architectural competition*", "architecture competition*",
    "arkitekttavling*", "projekttavling*", "arkitektkonkurranse*", "plan og designkonkurranse*",
    "architektonicka soutez*", "soutez o navrh*", "tervpalyazat*", "projekto konkurs*", "architekturinis konkurs*",
    "idejos konkurs*", "urbanistines idejos*",
]

# Avis clairement hors bâtiment : seuls ceux-là peuvent rester en « non »
NON_BUILDING_CATEGORY = [
    "supervision", "construction management", "project management", "surveying", "mapping",
    "inspection and testing", "technical inspection", "building-inspection", "building inspection",
    "bridge", "road", "pipeline", "sewer", "sewage", "railway construction", "railway engineering",
    "intercity railway", "railway works", "civil engineering consultancy", "photovoltaic", "solar", "battery",
    "heat pump", "electricity", "power", "substation", "wharf", "port management", "environmental monitoring",
    "energy-efficiency consultancy", "energy and related", "health and safety", "database", "tomography",
    "exhibition equipment", "furniture", "retail trade", "social work", "daycare services", "counselling",
    "general management consultancy", "heating-system design", "mechanical and electrical",
    "load-bearing structure", "traffic", "footpath", "waste", "water", "dam", "tunnel", "consultative engineering",
    "technical planning", "engineering-design services for industrial", "construction consultancy",
    "construction-site supervision", "construction-related services", "technical assistance", "draft plans",
    "feasibility study", "rural areas", "pipeline-design", "parking lot", "fire-prevention installation",
    "building installation", "construction works for power",
]
NON_BUILDING_TITLE = [
    "tga*", "hls*", "elt*", "elektro*", "tragwerk*", "brandschutz*", "vermessung*", "sigeko*",
    "bauuberwachung*", "bauoberleitung*", "projektsteuerung*", "nadzor*", "inzynier kontraktu*",
    "inzyniera kontraktu*", "inspektor nadzoru*", "dozor*", "buvuzraudz*", "kanaliz*", "brucke*", "klaranlage*",
    "fotowolta*", "fotovolta*", "drogi*", "droga*", "ulicy*", "ulic*", "most*", "tilt*", "silnic*",
    "verkehrsanlagen*", "radweg*", "cyklostez*", "freianlagen*", "heizung*", "luftung*", "sanitar*",
    "gebaudeautomation*", "rahmenvertrag ingenieur*", "monitoring*",
]

# Fragments repérés n'importe où dans le titre normalisé (mots composés allemands, langues baltes, slaves...)
NON_BUILDING_SUBSTR = [
    "brucke", " brug", " most ", "mostu", "tilt", "kanaliz", "klaranlage", "kv ", "fotowolt", "fotovolt",
    "photovolt", "ricarica", "ladeinfra", "ladestation", "autoce", "gatv", " iela", "ielas", " ulic", " ul ",
    "ulice", " droga", " drogi", " drog ", "silnic", " cest", "strassen", "hochwasser", "damm", "punktwolk",
    "verkehrsnachfrag", "verkehrsanlag", " mkb", "naturvard", "markprojekt",
    "hydrotech", "zbiornik", "retencj", "nawigac", "plavebni", "skrzyzowan", "villamos",
    "circonvallazione", "tunnel", "galleri", "erschliessung", "lesnictw", "troksn", "bendrojo plano",
    "kvartalo", "parkhaus", "parkovaci", "parking", "atkritum", "upravny vody", "uprava vody", "rail corridor",
    " kolej", "wasserwirtschaft", "wasserversorg", "elektriz", "electrific", "wetland", "landfill", "deponie",
    "baustellenlogist", "sicherheitsplan", "baukg", "sigeko", "bauleitung",
    "freianlagen", "heckenstreifen", "mittelpark", "strand ", "radweg", "fussweg", "cyklo", "rower",
    "rekonstrukce ul", "przebudowa ul", "termomodern", "warmepump", "heizung", "luftung", "ogrzewan",
    "110 ", "linii napowietrz", "stacji 110", "ujecia wody", "instandhouden", "zabezpieczenie",
    "infrastruttur", "punktwolken", "dokumentacji projektowo kosztorysowej dla urzadzen",
]

STATION_SUBSTR = [
    "stacij", "stacija", "stacijas", "station", "nadrazi", "dworzec", "bahnhof", "stazion", "terminal",
    "flughafen", "airport", "lotnisk", "letist", "remont", "werkstatt", "werkhof", "betriebshof", "depot",
    "zajezdni", "dzelzcela pasazier", "pasazieru",
]


def is_contest(G, row):
    if str(row.get("nature") or "").upper().startswith("CN-DESG"):
        return True
    t = G.normalize(clean_title(row.get("title_en_ted") or ""))
    return bool(G.hits(t, CONTEST_TERMS))


def is_non_building(G, row):
    """Vrai si l'avis est clairement hors bâtiment (le « non » de Leman est alors gardé)."""
    if is_contest(G, row):
        return False
    parts = [s.strip().lower() for s in str(row.get("title_en_ted") or "").split(" – ")]
    cat = parts[1] if len(parts) >= 3 else ""
    title_n = G.normalize(clean_title(row.get("title_en_ted") or row.get("title") or ""))
    # une gare, un terminal ou un dépôt reste toujours à étudier
    if any(f in title_n for f in STATION_SUBSTR):
        return False
    # catégorie TED : ignorée quand elle commence par « Architectural » (ex. « Architectural, engineering and surveying »)
    if not cat.startswith("architect") and any(w in cat for w in NON_BUILDING_CATEGORY):
        return True
    if any(f in title_n for f in NON_BUILDING_SUBSTR):
        return True
    return bool(G.hits(title_n, NON_BUILDING_TITLE))


def rescue_no(G, df):
    """Leman ne peut pas dire « non » à un bâtiment ou à un concours : ces avis passent « à étudier »."""
    df["rescued"] = False
    for i, r in df.iterrows():
        if r.get("verdict") != "NO" or is_non_building(G, r):
            continue
        def _s(v):
            return "" if v is None or (isinstance(v, float) and pd.isna(v)) else str(v)
        typo = _s(r.get("typology")) if _s(r.get("typology")) not in ("", "OTHER") else (_s(r.get("eu_typology")) or "OTHER")
        df.at[i, "verdict"] = "MAYBE"
        df.at[i, "typology"] = typo
        df.at[i, "fit"] = "CORE" if typo in P.CORE_SECTORS else "PARTNER"
        df.at[i, "rescued"] = True
    return df


def eu_typology(G, row):
    """Typologie lue sur le titre d'origine, puis (deux mots-clés au moins) sur la description."""
    title_n = G.normalize(row.get("title_en_ted") or "")
    text_n = G.normalize(str(row.get("full_text") or "")[:3000])
    for typo, terms in EU_TYPOLOGY_PATTERNS.items():
        if G.hits(title_n, terms):
            return typo
    for typo, terms in EU_TYPOLOGY_PATTERNS.items():
        if len(G.hits(text_n, terms)) >= 2:
            return typo
    return ""


def is_works(row):
    """Marché de travaux d'après la catégorie TED (« Norway – Construction work – ... »)."""
    parts = [s.strip().lower() for s in str(row.get("title_en_ted") or "").split(" – ")]
    cat = parts[1] if len(parts) >= 3 else ""
    if not cat or "service" in cat or "supervision" in cat:
        return False
    return any(w in cat for w in WORKS_CATEGORY)


def fix_typology(G, df):
    """Après Leman : une typologie « OTHER » prend la typologie reconnue, un marché de travaux devient
    une conception-réalisation, un secteur coeur de métier passe du groupe partenaire au coeur."""
    for i, r in df.iterrows():
        typo = r.get("eu_typology") or ""
        if (r.get("typology") in (None, "", "OTHER")) and typo and r.get("verdict") != "NO":
            df.at[i, "typology"] = typo
            if typo in P.CORE_SECTORS and r.get("fit") == "PARTNER":
                df.at[i, "fit"] = "CORE"
        if r.get("eu_works") and r.get("verdict") != "NO":
            df.at[i, "contract_type"] = "DESIGN_BUILD"
            if r.get("verdict") == "GO":
                df.at[i, "verdict"] = "MAYBE"
    return df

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
Titre d'origine (TED) : {title_en}
Typologie probable d'après les mots-clés du titre : {hint}
Marché de travaux d'après TED : {works} (si oui, c'est une conception-réalisation : contract_type DESIGN_BUILD).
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
        f"{cpv_clause} AND {EU_NOTICE_TYPES} AND publication-date>={since} AND NOT buyer-country IN (FRA ESP)",
        f"{cpv_clause} AND {EU_NOTICE_TYPES} AND publication-date>={since}",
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
    kept, reasons, rejected = [], {}, []
    for r in G.dedupe(rows):
        r["title"] = r["title_fr_ted"] or r["title"]
        ok, why, sector, score, matched, ctype = G.prefilter(r)
        typo = eu_typology(G, r)
        r["eu_typology"] = typo
        r["eu_works"] = is_works(r)
        # un secteur coeur de métier reconnu dans le titre d'origine est repêché
        if not ok and why.startswith("hors cibles et") and typo in P.CORE_SECTORS:
            ok, why, sector, score, matched, ctype = True, "ok (repêché, titre d'origine)", typo, 10, typo.lower(), G.contract_type_of(r)
        # un concours n'est jamais écarté, sauf date limite passée ou trop proche
        if not ok and "date limite" not in why and is_contest(G, r):
            ok, why, sector, score, matched, ctype = True, "ok (concours, repêché)", typo or "OTHER", 15, "concours", "ARCHITECT_LED"
        if not ok:
            rejected.append({"reason": why, "deadline": r.get("deadline"), "country": r.get("country"),
                             "title_en_ted": r.get("title_en_ted"), "nature": r.get("nature"),
                             "procedure": r.get("procedure"), "cpv_code": r.get("cpv_code"),
                             "buyer_name": r.get("buyer_name"), "url": r.get("url")})
        if ok:
            if typo and sector not in P.CORE_SECTORS + P.SPECIAL_TRACKS and (sector in ("", "OTHER") or typo in P.CORE_SECTORS):
                sector = typo
                if typo in P.CORE_SECTORS:
                    score += 10
            if r["eu_works"]:
                ctype = "DESIGN_BUILD"
        reasons[why] = reasons.get(why, 0) + 1
        if ok:
            r.update({"sector": sector, "prefilter_score": score, "keywords": matched, "contract_type": ctype})
            kept.append(r)
    P.ARCHITECTURE_CPV_PREFIXES = original_arch
    pd.DataFrame(rejected, columns=["reason", "deadline", "country", "title_en_ted", "nature", "procedure",
                                    "cpv_code", "buyer_name", "url"]).sort_values(["reason", "deadline"]).to_csv(
        os.path.join(out_dir, "gbadw_rejected.csv"), index=False, encoding="utf-8-sig")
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
        G.leman_prompt = lambda row: original_prompt(row) + EU_NOTE.format(
            country=row.get("country") or "?",
            title_en=clean_title(row.get("title_en_ted") or ""),
            hint=row.get("eu_typology") or "non reconnue",
            works="oui" if row.get("eu_works") else "non")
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
    for col in G.ANALYSIS_FIELDS + ["first_seen", "buyer_profile_uri", "dce_url", "country", "title_en_ted",
                                    "eu_typology", "eu_works"]:
        if col not in df.columns:
            df[col] = None
    df = rescue_no(G, df)
    _log(G, f"Europe : {int(df['rescued'].sum())} « non » de Leman repassés « à étudier » (bâtiment ou concours)")
    df = fix_typology(G, df)
    _log(G, f"Europe typologies : {df['typology'].value_counts().to_dict()}")
    _log(G, f"Europe conceptions-réalisations : {int((df['contract_type'] == 'DESIGN_BUILD').sum())}")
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
