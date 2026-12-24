"""
KRIBBL — Pipeline GBADW (mono-client GIL BARTOLOME ADW)

Étapes :
  1. BOAMP  : avis dont la date limite de réponse n'est pas passée
  2. TED    : avis France, CPV de conception + CPV de bâtiments cibles (pour les
              conceptions-réalisations et marchés globaux publiés en travaux), date limite non passée
  3. Préfiltre déterministe : live + mission de conception + secteur
     (transport / industriel et maintenance / santé) + type de contrat
     (la conception-réalisation est gardée mais marquée DESIGN-AND-BUILD)
  4. Leman  : verdict GO / MAYBE / NO sur le texte complet de l'avis
  5. Sorties: data/gbadw_feed.csv, data/gbadw_rundown.md (récap pour Pablo),
              résumé GitHub Actions, upload Supabase
  6. Espagne : gbadw_spain.py (Plataforma de Contratación del Sector Público), mêmes étapes,
              sorties dans data/espagne/
  7. Europe : gbadw_europe.py (TED, tous pays hors France et Espagne), mêmes étapes,
              sorties dans data/europe/

Usage local :
  python scripts/gbadw_pipeline.py                  # tout
  python scripts/gbadw_pipeline.py --no-ai          # préfiltre seulement
  python scripts/gbadw_pipeline.py --no-upload      # sans Supabase
  python scripts/gbadw_pipeline.py --source boamp   # une seule source
  python scripts/gbadw_pipeline.py --source spain   # Espagne seulement
  python scripts/gbadw_pipeline.py --no-spain       # sans l'Espagne
  python scripts/gbadw_pipeline.py --source europe  # Europe seulement
  python scripts/gbadw_pipeline.py --no-eu          # sans l'Europe

Variables d'environnement :
  OPENAI_API_KEY   (requis sauf --no-ai)
  LEMAN_MODEL      (défaut gpt-4o)
  SUPABASE_URL, SUPABASE_KEY
  GBADW_USER_ID    user_id Supabase du compte qui doit voir le feed
"""

import argparse
import json
import math
import os
import re
import sys
import time
import unicodedata
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pandas as pd
import requests

sys.path.insert(0, os.path.dirname(__file__))
import gbadw_profile as P  # noqa: E402

# ---------------------------------------------------------------------------
# Correctifs du 24/12/2026 (ne pas rater les marchés menés par une entreprise)
# Le cas d'école : Wissembourg / Lauterbourg (BOAMP 26-112482), marché global de
# performance pour deux sites de maintenance de trains, publié en TRAVAUX (CPV 45213320),
# sans "datelimitereponse" dans le BOAMP. Il était invisible à trois niveaux.
# ---------------------------------------------------------------------------
def _add(lst, extra):
    for t in extra:
        if t not in lst:
            lst.append(t)

_add(P.DESIGN_BUILD_TERMS, [
    "conception realisation et maintenance", "conception realisation maintenance",
    "conception construction maintenance", "conception realisation exploitation",
    "marche de partenariat", "contrat de partenariat", "marche public global",
])
_add(P.TRANSPORT_TERMS, [
    "remisage", "site de maintenance et de remisage", "sites de maintenance et de remisage",
    "technicentre", "atelier ferroviaire", "ateliers ferroviaires", "materiel roulant",
    "regiolis", "regio 2n", "regio2n", "ter", "rer", "transilien", "tgv", "train", "trains",
])
# SMR = site de maintenance et de remisage (ferroviaire), à ne pas confondre avec
# SMR = soins médicaux et de réadaptation (santé) : on n'ajoute pas "smr" seul.

P.CONTRACT_LABELS["DESIGN_BUILD"] = ("DESIGN-AND-BUILD: contractor leads. ACTION: propose GBADW as the "
                                     "architect of a contractor's team (Bouygues, Léon Grosse, Demathieu Bard, NGE, Vinci, Eiffage)")

for _ex in P.FEEDBACK_EXAMPLES:
    if "site de maintenance et de remisage ferroviaire" in _ex.get("title", ""):
        _ex["verdict"] = "MAYBE"
        _ex["reason"] = ("Programme dans la cible (maintenance ferroviaire) mais équipe menée par une entreprise : "
                         "à PROPOSER à une entreprise de construction, GBADW comme architecte de l'équipe "
                         "(décision de Jaime, oct. et déc. 2026). Ne jamais classer NO pour ce seul motif.")
P.FEEDBACK_EXAMPLES.append({
    "title": "Conception réalisation et maintenance de sites de maintenance et de remisage à Wissembourg et Lauterbourg (SPL Grand Est Infrastructures)",
    "contract_type": "DESIGN_BUILD",
    "verdict": "MAYBE",
    "reason": "Marché global de performance (dialogue compétitif, 75 M€) pour des ateliers de trains : cœur de cible "
              "MAINTENANCE. Équipe menée par une entreprise : à proposer immédiatement aux entreprises du CRM.",
})
P.VERDICT_RULES += """

MISE À JOUR (décembre 2026) : l'agence veut désormais être l'architecte des équipes menées par une
entreprise (conception-réalisation, marché global de performance, CREM) dans ses cibles, en particulier
les ateliers, sites de maintenance et de remisage (SMR ferroviaires), technicentres, dépôts et gares.
- Ces avis sont MAYBE (jamais NO pour ce seul motif), contract_type DESIGN_BUILD, et blocking_points
  doit dire : « à proposer à une entreprise de construction ».
- Un marché publié comme marché de TRAVAUX peut contenir la conception : s'il dit « conception »,
  « conception-réalisation » ou « marché global », c'est DESIGN_BUILD, pas « travaux seuls ».
- « SMR » dans un contexte ferroviaire (remisage, rames, matériel roulant, TER) est un site de maintenance,
  cible MAINTENANCE ou TRANSPORT, pas un établissement de santé.
"""

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(BASE_DIR, "data")
FEED_CSV = os.path.join(DATA_DIR, "gbadw_feed.csv")
PREFILTER_CSV = os.path.join(DATA_DIR, "gbadw_prefiltered.csv")
RUNDOWN_MD = os.path.join(DATA_DIR, "gbadw_rundown.md")

TODAY = datetime.now(ZoneInfo("Europe/Paris")).date()

BOAMP_BASE = "https://boamp-datadila.opendatasoft.com/api/explore/v2.1/catalog/datasets/boamp"
TED_SEARCH = "https://api.ted.europa.eu/v3/notices/search"

MAX_LEMAN = 500          # plafond de NOUVEAUX avis envoyés à Leman par run (les anciens sont repris du cache)
LEMAN_WORKERS = 4        # appels Leman en parallèle (au-delà, OpenAI limite le débit)
LEMAN_RETRIES = 6
NO_CREDIT = {"hit": False}   # passe à True dès qu'OpenAI répond "plus de crédit" : on arrête d'appeler
SEED_CSV = os.path.join(DATA_DIR, "gbadw_seed.csv")   # analyses d'un run précédent, pour amorcer le cache
PLATFORM_TABLE = "gbadw_tenders"  # table de la plateforme agence (une ligne par avis, clé publication_number)
LEMAN_TEXT_CHARS = 7000  # texte d'avis transmis à Leman
TED_LOOKBACK_DAYS = 150  # fenêtre de publication TED (le filtre "live" se fait sur la date limite)

HTTP = requests.Session()
HTTP.headers["User-Agent"] = "Kribbl-GBADW/1.0"
# Une connexion gardée ouverte pendant les minutes d'analyse Leman peut être fermée par Supabase :
# le PATCH/POST suivant tombe alors en "Remote end closed connection". On rejoue la requête
# (les écritures Supabase du pipeline sont idempotentes : PATCH is_live, upsert sur publication_number).
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
HTTP.mount("https://", HTTPAdapter(max_retries=Retry(
    total=4, connect=4, read=4, other=4, status=3, backoff_factor=2,
    status_forcelist=(502, 503, 504), allowed_methods=None, raise_on_status=False)))


RUN_LOG = os.path.join(DATA_DIR, "gbadw_run.log")   # journal du run, joint à l'artifact
TED_STATE = {"complete": False}                    # vrai seulement si TED France a été lu jusqu'au bout


def log(msg=""):
    print(msg, flush=True)
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(RUN_LOG, "a", encoding="utf-8") as f:
            f.write(str(msg) + "\n")
    except Exception:
        pass


# ===========================================================================
# Texte
# ===========================================================================

def normalize(text):
    if text is None or (isinstance(text, float) and math.isnan(text)):
        return ""
    text = unicodedata.normalize("NFKD", str(text).lower())
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = text.replace("œ", "oe").replace("æ", "ae")
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return f" {text.strip()} "


_PATTERNS = {}


def _pattern(term):
    if term not in _PATTERNS:
        t = normalize(term.rstrip("*")).strip()
        if term.endswith("*"):
            _PATTERNS[term] = re.compile(rf"(?<![a-z0-9]){re.escape(t)}")
        else:
            _PATTERNS[term] = re.compile(rf"(?<![a-z0-9]){re.escape(t)}(?![a-z0-9])")
    return _PATTERNS[term]


def hits(text_norm, terms):
    return [t for t in terms if _pattern(t).search(text_norm)]


def parse_json(raw):
    if isinstance(raw, (dict, list)):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            return parse_json(json.loads(raw))
        except Exception:
            return {}
    return {}


def as_list(v):
    if v is None:
        return []
    return v if isinstance(v, list) else [v]


def parse_date(value):
    """Accepte '2026-10-15', '2026-10-15T12:00:00+02:00', '2026-10-15+02:00', '20261015'."""
    if value is None:
        return None
    s = str(value).strip()
    m = re.match(r"(\d{4})-?(\d{2})-?(\d{2})", s)
    if not m:
        return None
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


# ===========================================================================
# 1. BOAMP
# ===========================================================================

BOAMP_FULLTEXT = ["maitrise", "architecte", "architecture", "concours", "conception",
                  "realisation", "remisage", "technicentre", "marche global",
                  "inspection", "audit", "diagnostic", "patrimoine", "participatif", "participative", "concertation"]

TEXT_KEYS = {
    "#text", "description", "Description", "intitule", "titreMarche", "Name", "Title",
    "cbc:Description", "cbc:Name", "cbc:Note", "cbc:ProcurementLegislationDocumentReference",
}
SKIP_KEYS = {
    "uri", "url", "href", "id", "code", "@listName", "@schemeID", "@languageID",
    "@schemeName", "cbc:ID", "cbc:CustomizationID", "cbc:UBLVersionID",
    "cbc:VersionID", "cbc:RegulatoryDomain",
}


def donnees_text(raw):
    data = parse_json(raw)
    parts = []

    def walk(obj, depth=0):
        if depth > 14:
            return
        if isinstance(obj, dict):
            for k, v in obj.items():
                if k in SKIP_KEYS:
                    continue
                if k in TEXT_KEYS:
                    if isinstance(v, str) and len(v.strip()) > 8:
                        parts.append(v.strip())
                    elif isinstance(v, dict) and isinstance(v.get("#text"), str):
                        if len(v["#text"].strip()) > 8:
                            parts.append(v["#text"].strip())
                    elif isinstance(v, (dict, list)):
                        walk(v, depth + 1)
                elif isinstance(v, (dict, list)):
                    walk(v, depth + 1)
                elif isinstance(v, str):
                    v = v.strip()
                    if (len(v) > 40 and not v.startswith("http")
                            and not re.match(r"^[\d\-/+:\.T ]+$", v)):
                        parts.append(v)
        elif isinstance(obj, list):
            for it in obj:
                walk(it, depth + 1)

    walk(data)
    seen, out = set(), []
    for p in parts:
        key = p.lower()
        if key not in seen:
            seen.add(key)
            out.append(p)
    return " | ".join(out)


def donnees_cpvs(raw):
    data = parse_json(raw)
    cpvs = set()

    def walk(obj):
        if isinstance(obj, dict):
            for k, v in obj.items():
                if k == "cbc:ItemClassificationCode" and isinstance(v, dict):
                    if v.get("@listName") == "cpv" and "#text" in v:
                        cpvs.add(str(v["#text"]))
                elif k in ("classPrincipale", "CPV_CODE", "cpv") and isinstance(v, str):
                    cpvs.add(v)
                elif k == "CPV_CODE" and isinstance(v, dict) and v.get("@CODE"):
                    cpvs.add(str(v["@CODE"]))
                else:
                    walk(v)
        elif isinstance(obj, list):
            for it in obj:
                walk(it)

    walk(data)
    return sorted(c for c in cpvs if re.match(r"^\d{8}", c))


DCE_SKIP_HOSTS = ("boamp.fr", "ted.europa.eu", "europa.eu", "legifrance", "w3.org", "oasis-open", "telerecours",
                  "chorus-pro", "economie.gouv", "service-public")


import html as _html


def donnees_dce_url(raw):
    """Meilleur lien vers le dossier de consultation trouvé dans l'avis.
    Priorité : adresse des documents, puis adresse de dépôt, puis profil acheteur."""
    data = parse_json(raw)
    found = []

    def walk(obj, path):
        if isinstance(obj, dict):
            for k, v in obj.items():
                walk(v, path + "/" + str(k))
        elif isinstance(obj, list):
            for it in obj:
                walk(it, path)
        elif isinstance(obj, str):
            for u in re.findall(r"https?://[^\s\"'<>|]+", obj):
                found.append((path, _html.unescape(u).rstrip(".,;)")))

    walk(data, "")
    best, best_score = "", -1
    for path, u in found:
        low, pl = u.lower(), path.lower()
        if any(h in low for h in DCE_SKIP_HOSTS):
            continue
        if any(k in pl for k in ("callfortendersdocumentreference", "url_document", "urldocconsul", "document")):
            score = 100
        elif any(k in pl for k in ("url_participation", "tenderrecipient", "endpointid", "participation")):
            score = 60
        elif any(k in pl for k in ("url_information", "additionalinformation")):
            score = 50
        elif any(k in pl for k in ("buyerprofileuri", "url_profil_acheteur")):
            score = 20
        else:
            score = 10
        rest = re.sub(r"^https?://[^/]+", "", u)
        if "?" in rest or rest.strip("/").count("/") >= 1 or len(rest.strip("/")) > 12:
            score += 15   # lien profond : pointe sur la consultation, pas sur l'accueil
        if score > best_score:
            best, best_score = u, score
    return best


def is_deep_link(u):
    rest = re.sub(r"^https?://[^/]+", "", u or "")
    return bool(u) and ("?" in rest or len(rest.strip("/")) > 12)


def donnees_first(raw, key_fragments):
    data = parse_json(raw)

    def walk(obj):
        if isinstance(obj, dict):
            for k, v in obj.items():
                if any(f in k for f in key_fragments):
                    if isinstance(v, (str, int, float)) and str(v).strip():
                        return str(v).strip()
                    if isinstance(v, dict) and v.get("#text"):
                        return str(v["#text"]).strip()
                r = walk(v)
                if r:
                    return r
        elif isinstance(obj, list):
            for it in obj:
                r = walk(it)
                if r:
                    return r
        return None

    return walk(data) or ""


def boamp_fetch():
    since = TODAY.isoformat()
    text_clause = " OR ".join(f'"{t}"' for t in BOAMP_FULLTEXT)
    # Beaucoup d'avis européens (eForms) n'ont PAS de datelimitereponse : la date est dans
    # les données (ParticipationRequestReceptionPeriod) et datefindiffusion la reprend.
    # Sans cette clause, ~400 avis de maîtrise d'œuvre en cours étaient invisibles (24/12/2026).
    live = f'(datelimitereponse >= "{since}" OR (datelimitereponse is null AND datefindiffusion >= "{since}"))'
    where_full = f'{live} AND ({text_clause})'
    where_date = live

    strategies = [
        ("export+fulltext", "export", where_full, None),
        ("records+fulltext", "records", where_full, None),
        ("records+q (legacy)", "records", where_date, " OR ".join(BOAMP_FULLTEXT)),
    ]

    for label, mode, where, q in strategies:
        log(f"BOAMP stratégie : {label}")
        try:
            if mode == "export":
                r = HTTP.get(f"{BOAMP_BASE}/exports/json", params={"where": where}, timeout=300)
                if r.status_code != 200:
                    log(f"  HTTP {r.status_code} : {r.text[:300]}")
                    continue
                records = r.json()
                if isinstance(records, list):
                    log(f"  {len(records)} avis live récupérés")
                    return records
                continue

            records, offset = [], 0
            while offset < 9900:
                params = {"where": where, "limit": 100, "offset": offset,
                          "order_by": "datelimitereponse ASC"}
                if q:
                    params["q"] = q
                r = HTTP.get(f"{BOAMP_BASE}/records", params=params, timeout=60)
                if r.status_code != 200:
                    log(f"  HTTP {r.status_code} : {r.text[:300]}")
                    records = None
                    break
                batch = r.json().get("results", [])
                records.extend(batch)
                if len(batch) < 100:
                    break
                offset += 100
            if records is not None:
                log(f"  {len(records)} avis live récupérés")
                return records
        except Exception as e:
            log(f"  Erreur : {e}")
    log("BOAMP : toutes les stratégies ont échoué")
    return []


def boamp_deadline(rec, raw_donnees):
    """Date limite : champ BOAMP, sinon date des eForms (candidatures puis offres), sinon fin de diffusion."""
    d = parse_date(rec.get("datelimitereponse"))
    if d:
        return str(d)
    data = parse_json(raw_donnees)
    found = []

    def walk(obj, inside=False):
        if isinstance(obj, dict):
            for k, v in obj.items():
                hot = inside or any(f in k for f in ("ParticipationRequestReceptionPeriod",
                                                    "TenderSubmissionDeadlinePeriod",
                                                    "DATE_RECEPT", "DateLimite", "DATE_LIMITE"))
                if hot and isinstance(v, str):
                    pd_ = parse_date(v[:10])
                    if pd_:
                        found.append(pd_)
                walk(v, hot)
        elif isinstance(obj, list):
            for it in obj:
                walk(it, inside)

    walk(data)
    future = sorted(x for x in found if x >= TODAY)
    if future:
        return str(future[0])
    if found:
        return "PAST"
    d = parse_date(rec.get("datefindiffusion"))
    return str(d) if d else ""


def boamp_to_rows(records):
    rows = []
    for rec in records:
        nature = str(rec.get("nature") or rec.get("nature_libelle") or "").upper()
        type_marche = " ".join(str(x) for x in as_list(rec.get("type_marche"))).upper()
        raw_donnees = rec.get("donnees")
        dtext = donnees_text(raw_donnees)
        gestion = parse_json(rec.get("gestion"))
        resume = ""
        if isinstance(gestion, dict):
            resume = str((gestion.get("INDEXATION") or {}).get("RESUME_OBJET") or "")

        idweb = rec.get("idweb") or ""
        rows.append({
            "source": "BOAMP",
            "publication_number": idweb,
            "title": str(rec.get("objet") or "").strip(),
            "buyer_name": str(rec.get("nomacheteur") or "").strip(),
            "publication_date": str(rec.get("dateparution") or "")[:10],
            "deadline": boamp_deadline(rec, raw_donnees),
            "nature": nature,
            "type_marche": type_marche,
            "procedure": str(rec.get("procedure_libelle") or rec.get("type_procedure") or ""),
            "departement": " | ".join(str(d) for d in as_list(rec.get("code_departement")) if d),
            "cpv_code": " | ".join(donnees_cpvs(raw_donnees)),
            "estimated_value": donnees_first(raw_donnees, ["EstimatedOverallContractAmount", "VALEUR_ESTIMEE", "MONTANT"]),
            "url": rec.get("url_avis") or f"https://www.boamp.fr/pages/avis/?q=idweb:{idweb}",
            "buyer_profile_uri": donnees_first(raw_donnees, ["BuyerProfileURI", "URL_PROFIL_ACHETEUR"]),
            "dce_url": donnees_dce_url(raw_donnees),
            "country": "France",
            "full_text": " | ".join(p for p in [
                str(rec.get("objet") or ""), resume,
                " | ".join(str(x) for x in as_list(rec.get("descripteur_libelle"))),
                dtext,
            ] if p.strip()),
        })
    return rows


# ===========================================================================
# 2. TED
# ===========================================================================

TED_CPVS = [
    "71000000", "71200000", "71210000", "71220000", "71221000", "71222000",
    "71223000", "71230000", "71240000", "71241000", "71242000", "71250000",
    "71251000", "71300000", "71310000", "71311000", "71311200", "71311210",
    "71311220", "71311230", "71311240", "71311300", "71320000", "71322000",
    "71400000", "71410000", "71420000",
    "71315300", "71315400", "71631000", "71631300",   # inspection et audit de bâtiments
    "71315000", "71315200", "71318000", "71356000", "71356300", "71530000", "71621000",  # AMO, conseil et expertise technique
]
# Bâtiments des cibles : servent à attraper les conceptions-réalisations et marchés globaux
# publiés comme marchés de travaux (ils ne portent alors aucun CPV 71). Le préfiltre ne garde
# ces avis que s'ils contiennent la conception (DESIGN_BUILD).
TED_DB_CPVS = [
    "45213320",  # bâtiments ferroviaires (ateliers, SMR, technicentres)
    "45213300",  # bâtiments liés au transport
    "45213310", "45213311", "45213312", "45213313", "45213314", "45213315", "45213316",  # routier, gares routières, parkings
    "45213321",  # gares
    "45213322",  # terminaux routiers
    "45213330", "45213331", "45213332", "45213333",  # aéroports
    "45213340",  # bâtiments liés au transport par eau
    "45213350",  # bâtiments liés à divers moyens de transport
    "45213250", "45213251", "45213252",  # bâtiments industriels, unités industrielles, ateliers
    "45215100", "45215140", "45215141", "45215142", "45215143", "45215144",  # santé, hôpitaux
    "45216121", "45216122",  # casernes de pompiers, centres de secours
]
TED_EUROPE_LOOKBACK_DAYS = 75   # piste "participation" : toute l'Europe, fenêtre plus courte
TED_BASE_FIELDS = ["publication-number", "notice-title", "buyer-name", "buyer-country",
                   "description-lot", "publication-date"]
TED_OPTIONAL_FIELDS = [
    "deadline-receipt-tender-date-lot", "deadline-receipt-request-date-lot",
    "deadline-receipt-request", "deadline-date-lot", "deadline",
    "notice-type", "procedure-type", "estimated-value-lot", "estimated-value-proc",
    "place-of-performance-city-lot", "organisation-city-buyer", "classification-cpv",
    "document-url-lot", "submission-url-lot", "buyer-profile",
]


def ted_post(query, fields, page=1, limit=250):
    payload = {"query": query, "fields": fields, "page": page, "limit": limit,
               "scope": "ACTIVE", "paginationMode": "PAGE_NUMBER"}
    r = HTTP.post(TED_SEARCH, json=payload, timeout=60,
                  headers={"Content-Type": "application/json", "Accept": "application/json"})
    if r.status_code == 400 and "scope" in r.text.lower():
        payload["scope"] = "ALL"
        r = HTTP.post(TED_SEARCH, json=payload, timeout=60,
                      headers={"Content-Type": "application/json", "Accept": "application/json"})
    return r


def ted_post_retry(query, fields, page=1, limit=250, tries=5):
    """Comme ted_post, mais réessaie sur limite de débit ou erreur serveur (429, 5xx, coupure réseau)."""
    r = None
    for attempt in range(tries):
        try:
            r = ted_post(query, fields, page=page, limit=limit)
            if r.status_code not in (429, 500, 502, 503, 504):
                return r
        except Exception as e:
            log(f"    TED coupure réseau ({attempt + 1}/{tries}) : {e}")
        time.sleep(min(60, 5 * (attempt + 1) ** 2))
    return r


def ted_run(queries, label, max_pages=20):
    """Essaie les requêtes dans l'ordre, garde la première acceptée, puis pagine."""
    query = None
    for q in queries:
        try:
            r = ted_post_retry(q, TED_BASE_FIELDS, limit=1)
            if r is not None and r.status_code == 200:
                query = q
                break
            log(f"{label} requête refusée ({getattr(r, 'status_code', '?')}) : {q[:80]}… {getattr(r, 'text', '')[:200]}")
        except Exception as e:
            log(f"{label} erreur : {e}")
    if not query:
        log(f"{label} : aucune requête acceptée")
        return []
    log(f"{label} requête : {query[:140]}…")

    fields = list(TED_BASE_FIELDS)
    for f in TED_OPTIONAL_FIELDS:
        try:
            r = ted_post_retry(query, fields + [f], limit=1)
            if r is not None and r.status_code == 200:
                fields.append(f)
            time.sleep(0.2)
        except Exception:
            pass
    log(f"{label} champs : {fields}")

    notices, complete = [], False
    for page in range(1, max_pages + 1):
        r = ted_post_retry(query, fields, page=page)
        if r is None or r.status_code != 200:
            log(f"{label} page {page} : HTTP {getattr(r, 'status_code', '?')} {getattr(r, 'text', '')[:200]}")
            break
        batch = r.json().get("notices") or r.json().get("results") or []
        notices.extend(batch)
        log(f"{label} page {page} : {len(batch)} avis")
        if len(batch) < 250:
            complete = True
            break
        time.sleep(1.0)
    else:
        complete = True   # plafond de pages atteint sans erreur
    log(f"{label} : {len(notices)} avis récupérés" + ("" if complete else " (LECTURE INTERROMPUE)"))
    ted_run.complete = complete
    return notices


def ted_fetch():
    since = (TODAY - timedelta(days=TED_LOOKBACK_DAYS)).strftime("%Y%m%d")
    cpv_clause = f"classification-cpv IN ({' '.join(TED_CPVS + TED_DB_CPVS)})"
    notices = ted_run([
        f"buyer-country=FRA AND {cpv_clause} AND publication-date>={since}",
        f"place-of-performance=FRA AND {cpv_clause} AND publication-date>={since}",
        f"{cpv_clause} AND publication-date>={since}",
    ], "TED")
    TED_STATE["complete"] = bool(notices) and getattr(ted_run, "complete", False)
    return notices


def ted_fetch_participation():
    """Budgets participatifs et participation citoyenne, tous pays (TED couvre toute l'Europe).

    Deux passes, réunies : le plein texte sur les expressions, puis le CPV 98300000 seul
    (code fourre-tout : le tri se fait ensuite dans le préfiltre, sur les mêmes expressions).
    """
    since = (TODAY - timedelta(days=TED_EUROPE_LOOKBACK_DAYS)).strftime("%Y%m%d")
    phrases = " OR ".join(f'"{t}"' for t in P.PARTICIPATION_TED_PHRASES)
    found = {}
    for label, queries, pages in (
        ("TED Europe (plein texte)", [
            f"FT~({phrases}) AND publication-date>={since}",
            f"FT IN ({' '.join(chr(34) + t + chr(34) for t in P.PARTICIPATION_TED_PHRASES)}) AND publication-date>={since}",
            f"notice-title~({phrases}) AND publication-date>={since}",
        ], 8),
        ("TED Europe (CPV 98300000)", [
            f"classification-cpv={P.PARTICIPATION_CPV} AND publication-date>={since}",
            f"classification-cpv IN ({P.PARTICIPATION_CPV}) AND publication-date>={since}",
        ], 12),
    ):
        for n in ted_run(queries, label, max_pages=pages):
            found[n.get("publication-number", id(n))] = n
    log(f"TED Europe : {len(found)} avis au total pour la piste participation")
    return list(found.values())


def ted_text(value, langs=("fra", "FRA", "fr", "eng", "ENG", "en")):
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        return " | ".join(t for t in (ted_text(v, langs) for v in value) if t)
    if isinstance(value, dict):
        for lg in langs:
            if lg in value:
                return ted_text(value[lg], langs)
        for v in value.values():
            t = ted_text(v, langs)
            if t:
                return t
    return str(value)


def ted_dates(value):
    out = []
    for v in as_list(value):
        if isinstance(v, dict):
            for x in v.values():
                out.extend(ted_dates(x))
        else:
            d = parse_date(v)
            if d:
                out.append(d)
    return out


def ted_to_rows(notices, europe=False):
    """europe=True : piste participation, tous pays gardés, marqués track=participation."""
    rows = []
    for n in notices:
        countries = ted_text(n.get("buyer-country"))
        french = (not countries) or "FRA" in countries.upper() or "FR" in countries.upper().split(" | ")
        if not french and not europe:
            continue

        deadlines = []
        for f in ["deadline-receipt-request-date-lot", "deadline-receipt-request",
                  "deadline-receipt-tender-date-lot", "deadline-date-lot", "deadline"]:
            deadlines.extend(ted_dates(n.get(f)))
        future = sorted(d for d in deadlines if d >= TODAY)
        deadline = str(future[0]) if future else ("PAST" if deadlines else "")

        pub = n.get("publication-number", "")
        url = ""
        links = n.get("links") or {}
        if isinstance(links, dict):
            html = links.get("html") or {}
            if isinstance(html, dict):
                url = html.get("FRA") or html.get("ENG") or next(iter(html.values()), "")
        url = url or f"https://ted.europa.eu/fr/notice/-/detail/{pub}"

        title = ted_text(n.get("notice-title"))
        desc = ted_text(n.get("description-lot"))
        rows.append({
            "source": "TED",
            "publication_number": pub,
            "title": title,
            "buyer_name": ted_text(n.get("buyer-name")),
            "publication_date": str(parse_date(n.get("publication-date")) or ""),
            "deadline": deadline,
            "nature": ted_text(n.get("notice-type")).upper(),
            "type_marche": "",
            "procedure": ted_text(n.get("procedure-type")),
            "departement": ted_text(n.get("place-of-performance-city-lot")) or ted_text(n.get("organisation-city-buyer")),
            "cpv_code": ted_text(n.get("classification-cpv")),
            "estimated_value": ted_text(n.get("estimated-value-lot")) or ted_text(n.get("estimated-value-proc")),
            "url": url,
            "buyer_profile_uri": ted_text(n.get("buyer-profile")),
            "dce_url": ted_text(n.get("document-url-lot")).split(" | ")[0].split(", ")[0]
                       or ted_text(n.get("submission-url-lot")).split(" | ")[0].split(", ")[0],
            "country": "France" if french else (countries.split(" | ")[0] or "Europe"),
            "track": "participation" if europe else "",
            "full_text": f"{title} | {desc}",
        })
    return rows


# ===========================================================================
# 3. Préfiltre
# ===========================================================================

def sector_scores(title_n, text_n):
    scores = {}
    for sector, kw in P.SECTORS.items():
        s = 0
        matched = []
        for weight, terms in ((3, kw["strong"]), (1, kw["weak"])):
            for t in hits(text_n, terms):
                s += weight
                matched.append(t)
            s += weight * len(hits(title_n, terms))  # le titre compte double
        scores[sector] = (s, matched)
    return scores


def contract_type_of(row):
    """Type de contrat déterministe (Leman le confirme ensuite)."""
    head = normalize(row["title"] + " " + row["procedure"] + " " + row["full_text"][:3000])
    if hits(head, P.DESIGN_BUILD_TERMS):
        return "DESIGN_BUILD"
    title_n = normalize(row["title"])
    if hits(title_n, ["concours", "maitrise d oeuvre", "maitrise d uvre", "moe"]):
        return "ARCHITECT_LED"
    if hits(title_n, P.PLANNING_TERMS + ["etude", "etudes"]):
        return "STUDY"
    if hits(head, ["concours", "maitrise d oeuvre", "maitrise d uvre"]):
        return "ARCHITECT_LED"
    return "OTHER"


def prefilter(row):
    """Retourne (garder, raison, secteur, score, mots-clés, type de contrat)."""
    title_n = normalize(row["title"])
    text_n = normalize(row["title"] + " " + row["full_text"])

    # live
    dl = parse_date(row["deadline"])
    if row["deadline"] == "PAST":
        return False, "date limite passée", "", 0, "", ""
    if dl and dl < TODAY:
        return False, "date limite passée", "", 0, "", ""
    if dl and (dl - TODAY).days < 3:
        return False, "date limite dans moins de 3 jours", "", 0, "", ""
    if not dl:
        pub = parse_date(row["publication_date"])
        if not pub or (TODAY - pub).days > 45:
            return False, "date limite inconnue et avis ancien", "", 0, "", ""

    # nature
    if any(f in row["nature"] for f in P.EXCLUDED_NATURE_FRAGMENTS):
        return False, f"nature {row['nature']}", "", 0, "", ""
    if row["nature"].startswith(("CAN", "VEAT")):  # TED : attribution
        return False, f"type d'avis {row['nature']}", "", 0, "", ""
    if row["nature"].startswith("PIN"):  # préinformation : gardée seulement dans le cœur de cible (signal amont)
        if not hits(title_n, P.TRANSPORT_TERMS + ["atelier", "maintenance", "remisage", "technicentre", "depot"]):
            return False, "préinformation hors cœur de cible", "", 0, "", ""
    if "FOURNITURES" in row["type_marche"] and "SERVICES" not in row["type_marche"]:
        return False, "marché de fournitures", "", 0, "", ""

    cpvs_row = [c.strip() for c in str(row["cpv_code"]).split("|") if c.strip()]

    # piste participation (toute l'Europe) : budget participatif, participation citoyenne
    europe = row.get("track") == "participation"
    strong = hits(text_n if europe else title_n, P.PARTICIPATION_STRONG)   # en France : dans le titre seulement
    weak_title = hits(title_n, P.PARTICIPATION_WEAK)
    if strong or weak_title:
        m = sorted(set(strong + weak_title))[:8]
        return True, "ok participation citoyenne", "PARTICIPATION", 12 + 3 * len(hits(title_n, P.PARTICIPATION_STRONG)), ", ".join(m), "STUDY"
    if europe:
        return False, "Europe : CPV services divers sans participation citoyenne", "", 0, "", ""

    # piste inspection : état d'un parc de bâtiments, audits, schémas directeurs immobiliers
    insp = hits(title_n, P.INSPECTION_TERMS)
    insp_cpv = any(c.startswith(P.INSPECTION_CPV_PREFIXES) for c in cpvs_row)
    if (insp or insp_cpv) and hits(text_n, P.INSPECTION_CONTEXT):
        ex = hits(title_n, P.INSPECTION_EXCLUSIONS)
        if ex:
            return False, f"inspection hors cible : {ex[0]}", "", 0, "", ""
        if "TRAVAUX" in row["type_marche"] or ("FOURNITURES" in row["type_marche"]):
            return False, "inspection : pas un marché de services", "", 0, "", ""
        return True, "ok inspection de bâtiments", "INSPECTION", 8 + 2 * len(insp), ", ".join(sorted(set(insp))[:8]) or "CPV inspection", "STUDY"

    # type de contrat : la conception-réalisation est gardée mais marquée
    ctype = contract_type_of(row)

    # avis dont tous les CPV sont des travaux (45...) : gardés seulement s'ils contiennent la conception
    if cpvs_row and all(c.startswith("45") for c in cpvs_row) and ctype != "DESIGN_BUILD":
        return False, "travaux seuls (CPV 45)", "", 0, "", ""

    # exclusions titre (« maintenance des… » ne tue pas un marché global conception-réalisation-maintenance)
    ex = hits(title_n, P.TITLE_EXCLUSIONS)
    if ex and ctype == "DESIGN_BUILD":
        ex = [x for x in ex if not x.startswith(("maintenance", "entretien", "contrat d entretien"))]
    if ex:
        return False, f"exclusion titre : {ex[0]}", "", 0, "", ""
    planning = hits(title_n, P.PLANNING_TERMS)
    if hits(title_n, P.AMO_TERMS) and not hits(title_n, ["maitrise d oeuvre", "moe", "concours"]) and not planning:
        return False, "AMO seule", "", 0, "", ""

    # mission de conception (une conception-réalisation en contient une par définition,
    # et elle est souvent publiée comme marché de travaux)
    if ctype != "DESIGN_BUILD":
        cpvs = [c.strip() for c in str(row["cpv_code"]).split("|") if c.strip()]
        cpv_ok = any(c.startswith(P.MISSION_CPV_PREFIXES) for c in cpvs)
        mission = hits(text_n, P.MISSION_TERMS)
        if not cpv_ok and not mission:
            return False, "pas de mission de conception", "", 0, "", ""
        if "TRAVAUX" in row["type_marche"]:
            return False, "marché de travaux", "", 0, "", ""

    # secteur
    scores = sector_scores(title_n, text_n)
    if scores.get("TRANSPORT", (0,))[0] and not hits(text_n, P.TRANSPORT_TERMS):
        scores["TRANSPORT"] = (0, [])
    best = max(scores, key=lambda k: scores[k][0])
    best_score, matched = scores[best]
    if best_score < P.SECTOR_MIN_SCORE:
        # hors cible : gardé seulement si le titre ou le CPV annonce une vraie mission d'architecte
        cpvs_all = [c.strip() for c in str(row["cpv_code"]).split("|") if c.strip()]
        strict = hits(title_n, P.STRICT_MOE_TERMS) or any(c.startswith(P.ARCHITECTURE_CPV_PREFIXES) for c in cpvs_all)
        if not strict:
            return False, "hors cibles et pas de mission d'architecte dans le titre", "", best_score, "", ""
        nb = hits(title_n, P.NON_BUILDING_TITLE_TERMS)
        if nb:
            return False, "hors cibles : infrastructure ou lot technique", "", best_score, "", ""
        typo, tmatched = "OTHER", []
        for name, terms in P.TYPOLOGIES.items():
            h = hits(title_n, terms)
            if h:
                typo, tmatched = name, h
                break
        if typo == "OTHER":
            for name, terms in P.TYPOLOGIES.items():
                h = hits(text_n, terms)
                if len(h) >= 2:
                    typo, tmatched = name, h
                    break
        bonus = 10 if hits(title_n, ["concours"]) else 0
        why = "ok autre typologie"
        return True, why, typo, 1 + bonus, ", ".join(sorted(set(tmatched))[:8]), ctype

    bonus = 10 if hits(title_n, ["concours"]) else 0
    bonus += 5 if hits(title_n, ["maitrise d oeuvre", "moe"]) else 0
    if ctype == "DESIGN_BUILD":
        bonus -= 20
    why = "ok (conception-réalisation, marquée)" if ctype == "DESIGN_BUILD" else "ok"
    return True, why, best, best_score + bonus, ", ".join(sorted(set(matched))[:8]), ctype


def dedupe(rows):
    seen, out = set(), []
    for r in sorted(rows, key=lambda r: 0 if r["source"] == "BOAMP" else 1):
        t = re.sub(r"^\s*france\s*[-–]\s*[^-–]+[-–]\s*", "", r["title"], flags=re.I)
        key = normalize(t)[:60] + "|" + normalize(r["buyer_name"])[:20]
        if key in seen:
            continue
        seen.add(key)
        out.append(r)
    return out


# ===========================================================================
# 4. Leman
# ===========================================================================

def leman_prompt(row):
    refs = "\n".join(
        f"- {r.get('name')} ({r.get('type')}, {r.get('location')}, {r.get('year')}, {r.get('amount', '')}, {r.get('role', '')})"
        for r in P.REFERENCES
    ) or "- (références non renseignées : ne pas pénaliser, signaler seulement les exigences de références)"
    examples = "\n".join(
        f"- « {e['title']} » → {e.get('contract_type', '?')}, {e['verdict']} : {e['reason']}"
        for e in P.FEEDBACK_EXAMPLES
    ) or "- (aucun pour l'instant)"

    return f"""Tu es Leman, analyste des marchés publics (France, et toute l'Europe pour la piste participation) pour UNE seule agence d'architecture. L'avis peut être rédigé dans une autre langue que le français : lis-le tel quel et réponds dans les langues demandées.

=== AGENCE ===
{P.AGENCY['name']} ({P.AGENCY['city']}, Espagne), fondée par {P.AGENCY['founders']}.
Spécialité : {P.AGENCY['specialty']}.
Cibles en France (cœur de métier) : bâtiments de transport et schémas directeurs de transport (gares, pôles d'échanges, aéroports), bâtiments industriels et de maintenance, tous les bâtiments liés à la santé.
Autres typologies : l'agence veut aussi les voir, pour y répondre avec des partenaires.
Éligibilité en France : {P.AGENCY['france_eligibility']}

Références :
{refs}

=== RÈGLES DE VERDICT ===
{P.VERDICT_RULES}

Verdicts corrigés par l'agence (à respecter pour des cas similaires) :
{examples}

=== AVIS ===
Source : {row['source']} ({row['publication_number']})
Titre : {row['title']}
Acheteur : {row['buyer_name']}
Pays : {row.get('country') or 'France'}
Localisation : {row['departement']}
Procédure : {row['procedure']}
Nature / type : {row['nature']} / {row['type_marche']}
CPV : {row['cpv_code']}
Valeur estimée : {row['estimated_value'] or 'non indiquée'}
Date limite : {row['deadline'] or 'non trouvée'}
Secteur pressenti (préfiltre) : {row['sector']}
Type de contrat pressenti (préfiltre, à vérifier) : {row.get('contract_type', 'OTHER')}

Texte de l'avis :
{row['full_text'][:LEMAN_TEXT_CHARS]}

=== RÉPONSE ===
Réponds UNIQUEMENT avec un objet JSON :
{{
  "contract_type": "ARCHITECT_LED" | "STUDY" | "DESIGN_BUILD" | "OTHER",
  "team_lead": "qui mène l'équipe candidate : architecte | entreprise de travaux | bureau d'études | inconnu",
  "verdict": "GO" | "MAYBE" | "NO",
  "relevance_score": 0-100 (utilise toute l'échelle),
  "architect_mission": true | false,
  "fit": "CORE" | "PARTNER" | "NO",
  "sector": "TRANSPORT" | "MAINTENANCE" | "HEALTH" | "OTHER",
  "typology": "TRANSPORT" | "MAINTENANCE" | "HEALTH" | "EDUCATION" | "HOUSING" | "SPORT" | "CULTURE" | "PUBLIC_OFFICES" | "HERITAGE" | "COMMERCE_TOURISM" | "URBAN_LANDSCAPE" | "INSPECTION" | "PARTICIPATION" | "OTHER",
  "project_type": "type de bâtiment/ouvrage, court",
  "program": "programme en une phrase",
  "location": "ville (département)",
  "procedure_type": "concours restreint | concours ouvert | procédure avec négociation | appel d'offres ouvert | conception-réalisation | marché global | autre",
  "mission": "mission demandée (ex : MOE mission de base + EXE)",
  "estimated_budget": "montant travaux ou honoraires si indiqué, sinon null",
  "budget_eur": montant des travaux en euros HT sous forme de nombre entier si indiqué, sinon null,
  "prize_eur": montant de la prime de concours en euros HT (nombre entier) si indiqué, sinon null,
  "teams_shortlisted": nombre d'équipes admises à concourir (nombre entier) si indiqué, sinon null,
  "deadline_type": "candidatures | offres | inconnu",
  "required_references": ["références exigées"],
  "minimum_revenue_required": "CA minimum exigé si indiqué, sinon null",
  "architect_mandatory": true | false | null,
  "consortium_required": true | false | null,
  "eligibility": "comment GBADW peut candidater (mandataire LPS, cotraitant d'une agence française, non éligible…)",
  "blocking_points": ["points bloquants concrets"],
  "summary_en": "2-3 phrases en ANGLAIS pour Pablo : le projet et pourquoi c'est (ou non) pour GBADW",
  "summary_fr": "même chose en français",
  "summary_es": "même chose en ESPAGNOL"
}}"""


def leman_one(row, model):
    from openai import OpenAI
    client = OpenAI(api_key=os.environ["OPENAI_API_KEY"])
    result = {}
    for attempt in range(LEMAN_RETRIES):
        if NO_CREDIT["hit"]:
            break
        try:
            resp = client.chat.completions.create(
                model=model,
                temperature=0,
                response_format={"type": "json_object"},
                messages=[{"role": "user", "content": leman_prompt(row)}],
            )
            result = json.loads(resp.choices[0].message.content)
            break
        except Exception as e:
            msg = str(e)
            if "insufficient_quota" in msg or "credit_balance" in msg or "no credits remaining" in msg:
                if not NO_CREDIT["hit"]:
                    log("    OpenAI : plus de crédit sur le compte. Les avis restants seront analysés au prochain run.")
                NO_CREDIT["hit"] = True
                break
            if "rate_limit" in msg or "429" in msg:
                time.sleep(min(60, 4 * (attempt + 1)))   # limite de débit : on attend, sans bruit
                continue
            log(f"    erreur ({attempt + 1}/{LEMAN_RETRIES}) : {msg[:200]}")
            time.sleep(3 * (attempt + 1))
    merged = dict(row)
    # côté prudent : si le préfiltre ou Leman voit une conception-réalisation, elle est marquée
    ctype = str(result.get("contract_type") or "").upper()
    if ctype not in P.CONTRACT_LABELS:
        ctype = row.get("contract_type") or "OTHER"
    if row.get("contract_type") == "DESIGN_BUILD":
        ctype = "DESIGN_BUILD"
    verdict = str(result.get("verdict") or "").upper() or "ERROR"
    fit = str(result.get("fit") or "").upper()
    typology = str(result.get("typology") or "").upper()
    if typology not in P.TYPOLOGY_LABELS:
        typology = row.get("sector") if row.get("sector") in P.TYPOLOGY_LABELS else "OTHER"
    special = row.get("sector") in P.SPECIAL_TRACKS
    if special:
        typology = row["sector"]          # la piste est décidée par le préfiltre
    elif typology in P.SPECIAL_TRACKS:
        typology = "OTHER"                # l'IA ne crée pas de piste à elle seule
    # le groupe se décide ici, pas dans la réponse de l'IA : une autre typologie n'est jamais un "non"
    arch = result.get("architect_mission")
    if isinstance(arch, str):
        arch = arch.strip().lower() in ("true", "vrai", "oui", "yes")
    if arch is None:
        arch = ctype in ("ARCHITECT_LED", "DESIGN_BUILD") and bool(result)
    if special:
        fit = "NO" if verdict == "NO" else "CORE"
        if ctype not in ("STUDY", "OTHER"):
            ctype = "STUDY"
    elif typology in P.CORE_SECTORS:
        fit = "NO" if (verdict == "NO" or (arch is False and ctype != "STUDY")) else "CORE"
    else:
        fit = "PARTNER" if arch else "NO"
    if fit == "NO":
        verdict = "NO"
    elif fit == "PARTNER":
        verdict = "MAYBE"
    elif verdict == "GO" and ctype == "DESIGN_BUILD":
        verdict = "MAYBE"
    elif verdict not in ("GO", "MAYBE"):
        verdict = "MAYBE"
    if not result:   # appel raté : ni verdict ni cache, l'avis sera réanalysé au prochain run
        verdict, fit = "ERROR", ("CORE" if typology in P.CORE_SECTORS else "PARTNER")

    def _int(v):
        try:
            return int(float(str(v).replace(" ", "").replace(",", ".")))
        except Exception:
            return None

    merged.update({
        "contract_type": ctype,
        "team_lead": result.get("team_lead"),
        "verdict": verdict,
        "fit": fit,
        "typology": typology,
        "relevance_score": result.get("relevance_score"),
        "leman_sector": result.get("sector"),
        "project_type": result.get("project_type"),
        "program": result.get("program"),
        "location": result.get("location"),
        "procedure_type": result.get("procedure_type"),
        "mission": result.get("mission"),
        "estimated_budget": result.get("estimated_budget"),
        "budget_eur": _int(result.get("budget_eur")),
        "prize_eur": _int(result.get("prize_eur")),
        "teams_shortlisted": _int(result.get("teams_shortlisted")),
        "deadline_type": result.get("deadline_type"),
        "required_references": json.dumps(result.get("required_references") or [], ensure_ascii=False),
        "minimum_revenue_required": result.get("minimum_revenue_required"),
        "architect_mandatory": result.get("architect_mandatory"),
        "consortium_required": result.get("consortium_required"),
        "eligibility": result.get("eligibility"),
        "blocking_points": json.dumps(result.get("blocking_points") or [], ensure_ascii=False),
        "summary_en": result.get("summary_en"),
        "summary_es": result.get("summary_es"),
        "summary": result.get("summary_fr"),
        "analysed": bool(result),
    })
    return merged


def leman_run(rows, model, light_model=None):
    """Analyse en parallèle. Les avis hors cible passent par le modèle léger."""
    from concurrent.futures import ThreadPoolExecutor
    light_model = light_model or model

    def work(args):
        i, row = args
        m = model if row.get("sector") in P.CORE_SECTORS + P.SPECIAL_TRACKS else light_model
        log(f"  Leman {i}/{len(rows)} [{m}] {row['title'][:70]}")
        return leman_one(row, m)

    with ThreadPoolExecutor(max_workers=LEMAN_WORKERS) as ex:
        return list(ex.map(work, enumerate(rows, 1)))


# ===========================================================================
# 5. Sorties
# ===========================================================================

TYPO_LABEL = P.TYPOLOGY_LABELS

ANALYSIS_FIELDS = [
    "contract_type", "team_lead", "verdict", "fit", "typology", "relevance_score",
    "project_type", "program", "location", "procedure_type", "mission", "estimated_budget",
    "budget_eur", "prize_eur", "teams_shortlisted", "deadline_type", "required_references",
    "eligibility", "blocking_points", "summary_en", "summary_es", "summary",
    "title_en", "title_es",
]


def translate_titles(df):
    """Traduit en anglais et en espagnol les titres qui ne le sont pas encore (modèle léger, par lots)."""
    if "OPENAI_API_KEY" not in os.environ or NO_CREDIT["hit"]:
        return df
    from openai import OpenAI
    client = OpenAI(api_key=os.environ["OPENAI_API_KEY"])
    model = os.environ.get("LEMAN_MODEL_LIGHT", "gpt-4o-mini")
    blank = lambda v: not isinstance(v, str) or not v.strip()
    todo = [i for i in df.index if blank(df.at[i, "title_en"]) or blank(df.at[i, "title_es"])]
    log(f"Titres à traduire : {len(todo)}")
    for start in range(0, len(todo), 25):
        idx = todo[start:start + 25]
        items = {str(n): str(df.at[i, "title"])[:300] for n, i in enumerate(idx)}
        prompt = ("Translate these French public procurement notice titles into English and Spanish. "
                  "Drop any leading 'France – <service category> –' prefix. Keep place names, client names and "
                  "acronyms as they are. Use the usual terms: 'maîtrise d'œuvre' = 'design team services' / "
                  "'dirección facultativa y proyecto', 'concours restreint' = 'restricted design competition' / "
                  "'concurso restringido'. Sentence case, no trailing period.\n"
                  'Answer with JSON only: {"0": {"en": "...", "es": "..."}, ...}\n\n'
                  + json.dumps(items, ensure_ascii=False))
        try:
            resp = client.chat.completions.create(model=model, temperature=0, response_format={"type": "json_object"},
                                                  messages=[{"role": "user", "content": prompt}])
            out = json.loads(resp.choices[0].message.content)
        except Exception as e:
            log(f"  traduction des titres interrompue : {str(e)[:160]}")
            break
        for n, i in enumerate(idx):
            t = out.get(str(n)) or {}
            if isinstance(t, dict):
                df.at[i, "title_en"] = t.get("en") or None
                df.at[i, "title_es"] = t.get("es") or None
    return df


def days_left(d):
    d = parse_date(d)
    return (d - TODAY).days if d else None


def _s(v):
    return v if isinstance(v, str) and v.strip() else ""


def _money(v):
    try:
        v = float(v)
        if math.isnan(v) or v <= 0:
            return ""
    except Exception:
        return ""
    return f"€{round(v / 1e6, 1):g}M" if v >= 1e6 else f"€{round(v / 1e3, 1):g}k"


def _entries(sub, lines):
    sub = sub.assign(_v=sub["verdict"].map({"GO": 0, "MAYBE": 1}).fillna(2),
                     _d=pd.to_datetime(sub["deadline"], errors="coerce"))
    for _, r in sub.sort_values(["_v", "_d"]).iterrows():
        dl = _s(r.get("deadline")) or "?"
        left = days_left(dl)
        left_s = f" ({left} days left)" if left is not None else ""
        ctype = _s(r.get("contract_type")) or "OTHER"
        if ctype == "DESIGN_BUILD":
            tag = "DESIGN-AND-BUILD"
        elif r.get("fit") == "PARTNER":
            tag = "With partner"
        else:
            tag = "GO" if r.get("verdict") == "GO" else "To study"
        new = " · NEW" if r.get("is_new") is True else ""
        lines.append(f"### [{tag}]{new} {r['title']}")
        lead = _s(r.get("team_lead"))
        lines.append(f"- **Contract:** {P.CONTRACT_LABELS.get(ctype, ctype)}" + (f" (team led by: {lead})" if lead else ""))
        lines.append(f"- **Typology:** {TYPO_LABEL.get(r.get('typology'), r.get('typology'))}")
        lines.append(f"- **Client:** {r['buyer_name']}" + (f", {_s(r.get('location'))}" if _s(r.get("location")) else ""))
        meta = [x for x in [_s(r.get("procedure_type")), _s(r.get("mission"))] if x]
        if meta:
            lines.append(f"- **Procedure:** {' / '.join(meta)}")
        money = [x for x in [
            (f"works {_money(r.get('budget_eur'))}" if _money(r.get("budget_eur")) else _s(r.get("estimated_budget"))),
            (f"prize {_money(r.get('prize_eur'))}" if _money(r.get("prize_eur")) else ""),
        ] if x]
        if money:
            lines.append(f"- **Budget:** {', '.join(money)}")
        dtype = _s(r.get("deadline_type"))
        lines.append(f"- **Deadline:** {dl}{left_s}" + (f", {dtype}" if dtype not in ("", "inconnu") else ""))
        if _s(r.get("summary_en")):
            lines.append(f"- {r['summary_en']}")
        try:
            blocks = json.loads(r.get("blocking_points") or "[]")
        except Exception:
            blocks = []
        if blocks:
            lines.append(f"- **Watch out:** {'; '.join(str(b) for b in blocks)}")
        lines.append(f"- {r['url']}")
        lines.append("")


def _num(v):
    try:
        return float(str(v).replace(" ", "").replace(",", "."))
    except (TypeError, ValueError):
        return 0.0


def is_major(r):
    """Gros projet : concours international, programme phare, gros budget ou grosse prime, acheteur national."""
    t = normalize(f"{r.get('title', '')} {r.get('procedure_type', '')} {r.get('procedure', '')}")
    b = normalize(str(r.get("buyer_name", "")))
    return bool(hits(t, P.MAJOR_TITLE_TERMS) or hits(b, P.MAJOR_BUYERS)
                or _num(r.get("budget_eur")) >= P.MAJOR_MIN_BUDGET_EUR
                or _num(r.get("prize_eur")) >= P.MAJOR_MIN_PRIZE_EUR)


def write_rundown(df):
    lines = [
        f"# Architecture tenders in France: {TODAY.strftime('%d %B %Y')}",
        "",
        "All building typologies, live notices only. Three groups: core business (transport, industrial and "
        "maintenance, healthcare), other typologies to consider with a partner, and design-and-build (contractor-led).",
        "",
    ]
    for col in ("verdict", "contract_type", "fit", "typology", "is_new"):
        if col not in df.columns:
            df = df.assign(**{col: None})
    keep = df[df["verdict"].isin(["GO", "MAYBE"])]
    if keep.empty:
        lines.append("_No relevant live notice found today._")
        _write_rundown_text("\n".join(lines))
        return
    db = keep[keep["contract_type"] == "DESIGN_BUILD"]
    rest = keep[keep["contract_type"] != "DESIGN_BUILD"]
    core = rest[rest["fit"] != "PARTNER"]
    partner = rest[rest["fit"] == "PARTNER"]
    new = keep[keep["is_new"] == True]  # noqa: E712
    major = keep[keep.apply(is_major, axis=1)]
    lines += [f"**{len(core)} core business** ({int((core['verdict'] == 'GO').sum())} GO, "
              f"{int((core['verdict'] == 'MAYBE').sum())} to study), **{len(partner)} with a partner**, "
              f"**{len(db)} design-and-build**. **{len(new)} new today.**", ""]

    # tableau de synthèse : une ligne par avis, trié par date limite
    lines += ["## Overview by deadline", "",
              "| Deadline | Group | Typology | Project | Client | Works | Contract |",
              "|---|---|---|---|---|---|---|"]
    ov = keep.assign(_d=pd.to_datetime(keep["deadline"], errors="coerce")).sort_values("_d")
    for _, r in ov.iterrows():
        grp = "Design-build" if r["contract_type"] == "DESIGN_BUILD" else ("Partner" if r["fit"] == "PARTNER" else "Core")
        title = str(r["title"]).replace("|", "/")
        title = re.sub(r"^\s*France\s*[-–]\s*[^-–]+[-–]\s*", "", title)[:90]
        lines.append(f"| {_s(r.get('deadline')) or '?'} | {grp}{' · NEW' if r.get('is_new') is True else ''} | "
                     f"{TYPO_LABEL.get(r.get('typology'), r.get('typology'))} | [{title}]({r['url']}) | "
                     f"{str(r['buyer_name']).replace('|', '/')[:40]} | {_money(r.get('budget_eur')) or _s(r.get('estimated_budget'))[:20]} | "
                     f"{_s(r.get('procedure_type'))[:30]} |")
    lines.append("")

    if not major.empty:
        lines += [f"## Major projects ({len(major)})", "",
                  "_International competitions, landmark programmes, big budgets or prizes: always shown first._", ""]
        _entries(major.assign(_d=pd.to_datetime(major["deadline"], errors="coerce")).sort_values("_d"), lines)

    if not new.empty:
        lines += [f"## New today ({len(new)})", ""]
        _entries(new, lines)

    lines += ["# Core business", ""]
    for sector in P.CORE_SECTORS:
        sub = core[core["typology"] == sector]
        if sub.empty:
            continue
        lines += [f"## {TYPO_LABEL[sector]} ({len(sub)})", ""]
        _entries(sub, lines)
    other_core = core[~core["typology"].isin(P.CORE_SECTORS)]
    if not other_core.empty:
        lines += [f"## Other ({len(other_core)})", ""]
        _entries(other_core, lines)

    if not partner.empty:
        lines += ["# Other typologies, with a partner", ""]
        for typo in [t for t in TYPO_LABEL if t not in P.CORE_SECTORS]:
            sub = partner[partner["typology"] == typo]
            if sub.empty:
                continue
            lines += [f"## {TYPO_LABEL[typo]} ({len(sub)})", ""]
            _entries(sub, lines)

    if not db.empty:
        lines += [f"# Design-and-build: contractor-led ({len(db)})", "",
                  "_A construction company leads the team and the architect is a subcontractor._", ""]
        _entries(db, lines)

    _write_rundown_text("\n".join(lines))


def _write_rundown_text(text):
    with open(RUNDOWN_MD, "w", encoding="utf-8") as f:
        f.write(text)
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        # le résumé GitHub est limité à 1 Mo : on tronque proprement
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(text[:900_000] + "\n")
    log(f"Récap : {RUNDOWN_MD}")


def clean(v):
    if v is None:
        return None
    if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
        return None
    if isinstance(v, str) and not v.strip():
        return None
    return v


BASE_COLUMNS = [
    "rank", "user_id", "verdict", "final_score", "relevance_score", "source",
    "publication_number", "publication_date", "title", "buyer_name", "country",
    "category", "priority_bucket", "cpv_code", "url", "summary", "why_it_matters",
    "location", "procedure_type", "main_discipline", "estimated_budget", "project_type",
    "program", "estimated_scale", "required_references", "required_references_count",
    "minimum_revenue_required", "required_certifications", "consortium_required",
    "architect_mandatory",
]
EXTRA_COLUMNS = ["deadline", "sector", "eligibility", "blocking_points", "summary_en", "contract_type"]


def supabase_upload(df):
    url, key = os.environ.get("SUPABASE_URL"), os.environ.get("SUPABASE_KEY")
    if not url or not key:
        log("Supabase non configuré, upload ignoré")
        return
    user_id = os.environ.get("GBADW_USER_ID") or None
    headers = {"apikey": key, "Authorization": f"Bearer {key}",
               "Content-Type": "application/json", "Prefer": "return=minimal"}

    feed = df[df["verdict"].isin(["GO", "MAYBE"])].copy()
    rows = []
    for i, (_, r) in enumerate(feed.iterrows(), 1):
        is_db = r.get("contract_type") == "DESIGN_BUILD"
        title = r.get("title")
        if is_db and title and not str(title).startswith("[DESIGN-AND-BUILD]"):
            title = f"[DESIGN-AND-BUILD] {title}"
        row = {
            "rank": i,
            "user_id": user_id,
            "verdict": r.get("verdict"),
            "final_score": r.get("final_score"),
            "relevance_score": r.get("relevance_score"),
            "source": r.get("source"),
            "publication_number": r.get("publication_number"),
            "publication_date": r.get("publication_date"),
            "title": title,
            "buyer_name": r.get("buyer_name"),
            "country": "France",
            "category": r.get("sector"),
            "priority_bucket": "DESIGN_BUILD" if is_db else ("CORE" if r.get("verdict") == "GO" else "SECONDARY"),
            "cpv_code": r.get("cpv_code"),
            "url": r.get("url"),
            "summary": r.get("summary"),
            "why_it_matters": r.get("eligibility"),
            "location": r.get("location"),
            "procedure_type": r.get("procedure_type"),
            "main_discipline": r.get("mission"),
            "estimated_budget": None,
            "project_type": r.get("project_type"),
            "program": r.get("program"),
            "estimated_scale": r.get("estimated_budget"),
            "required_references": r.get("required_references"),
            "required_references_count": None,
            "minimum_revenue_required": None,
            "required_certifications": "[]",
            "consortium_required": r.get("consortium_required"),
            "architect_mandatory": r.get("architect_mandatory"),
            "deadline": r.get("deadline") or None,
            "sector": r.get("sector"),
            "eligibility": r.get("eligibility"),
            "blocking_points": r.get("blocking_points"),
            "summary_en": r.get("summary_en"),
            "contract_type": r.get("contract_type"),
        }
        rows.append({k: clean(v) for k, v in row.items()})

    # purge de l'ancien feed
    flt = f"user_id=eq.{user_id}" if user_id else "id=gte.0"
    d = HTTP.delete(f"{url}/rest/v1/tenders?{flt}", headers=headers, timeout=30)
    log(f"Supabase DELETE ({flt}) : {d.status_code}")
    if not rows:
        return

    r = HTTP.post(f"{url}/rest/v1/tenders", headers=headers, json=rows, timeout=60)
    if r.status_code >= 400:
        log(f"Supabase POST {r.status_code} : {r.text[:300]}")
        log("Nouvel essai sans les colonnes GBADW (lancer scripts/gbadw_migration.sql pour les ajouter)")
        slim = [{k: v for k, v in row.items() if k in BASE_COLUMNS} for row in rows]
        r = HTTP.post(f"{url}/rest/v1/tenders", headers=headers, json=slim, timeout=60)
    log(f"Supabase POST : {r.status_code} {r.text[:200]}")
    r.raise_for_status()


# ===========================================================================
# 6. Table de la plateforme (gbadw_tenders) : cache des analyses et suivi "nouveau"
# ===========================================================================

def _sb():
    url, key = os.environ.get("SUPABASE_URL"), os.environ.get("SUPABASE_KEY")
    if not url or not key:
        return None, None
    return url.rstrip("/"), {"apikey": key, "Authorization": f"Bearer {key}", "Content-Type": "application/json"}


def platform_load():
    """Avis déjà connus, par publication_number. {} si la table n'existe pas encore."""
    url, headers = _sb()
    if not url:
        return {}
    known, offset = {}, 0
    while True:
        r = HTTP.get(f"{url}/rest/v1/{PLATFORM_TABLE}", headers=headers, timeout=60,
                     params={"select": "*", "limit": 1000, "offset": offset})
        if r.status_code != 200:
            log(f"Table {PLATFORM_TABLE} illisible ({r.status_code}) : {r.text[:200]}")
            log("  → lancer scripts/gbadw_platform.sql dans Supabase. Le run continue sans cache.")
            return seed_load()
        batch = r.json()
        for row in batch:
            known[str(row.get("publication_number"))] = row
        if len(batch) < 1000:
            break
        offset += 1000
    log(f"Cache : {len(known)} avis déjà connus dans {PLATFORM_TABLE}")
    if not known:
        return seed_load()
    return known


def seed_load():
    """Amorce le cache avec le feed d'un run précédent (data/gbadw_seed.csv), si la table est vide."""
    if not os.path.exists(SEED_CSV):
        return {}
    try:
        seed = pd.read_csv(SEED_CSV, dtype={"publication_number": str})
    except Exception as e:
        log(f"Seed illisible : {e}")
        return {}
    known = {}
    for _, r in seed.iterrows():
        d = {k: (None if (isinstance(v, float) and math.isnan(v)) else v) for k, v in r.items()}
        if d.get("verdict") in ("GO", "MAYBE", "NO"):
            d["summary_fr"] = d.get("summary")
            d["first_seen"] = str(TODAY - timedelta(days=1))   # déjà vus : pas "nouveaux" aujourd'hui
            known[str(d["publication_number"])] = d
    log(f"Cache amorcé depuis {SEED_CSV} : {len(known)} avis déjà analysés")
    return known


def from_cache(row, cached):
    """Reprend l'analyse stockée pour un avis déjà analysé."""
    merged = dict(row)
    for f in ANALYSIS_FIELDS:
        merged[f] = cached.get("summary_fr" if f == "summary" else f)
    for f in ("required_references", "blocking_points"):
        v = merged.get(f)
        merged[f] = json.dumps(v, ensure_ascii=False) if isinstance(v, (list, dict)) else (v or "[]")
    merged["analysed"] = True
    merged["first_seen"] = cached.get("first_seen")
    return merged


def platform_upload(df):
    url, headers = _sb()
    if not url:
        log("Supabase non configuré, upload plateforme ignoré")
        return
    rows = []
    for _, r in df.iterrows():
        def j(v):
            try:
                return json.loads(v) if isinstance(v, str) else (v if isinstance(v, list) else [])
            except Exception:
                return []
        buyer_uri = r.get("buyer_profile_uri") if isinstance(r.get("buyer_profile_uri"), str) else ""
        dce = r.get("dce_url") if isinstance(r.get("dce_url"), str) and r.get("dce_url") else buyer_uri
        row = {
            "publication_number": str(r.get("publication_number")),
            "source": r.get("source"),
            "title": r.get("title"),
            "title_en": r.get("title_en"),
            "title_es": r.get("title_es"),
            "buyer_name": r.get("buyer_name"),
            "location": r.get("location"),
            "departement": r.get("departement"),
            "url": r.get("url"),
            "dce_url": dce or None,
            "platform": "AWS" if "marches-publics.info" in dce else ("PLACE" if "marches-publics.gouv.fr" in dce else None),
            "publication_date": r.get("publication_date") or None,
            "deadline": r.get("deadline") or None,
            "deadline_type": r.get("deadline_type"),
            "typology": r.get("typology"),
            "fit": r.get("fit"),
            "contract_type": r.get("contract_type"),
            "team_lead": r.get("team_lead"),
            "verdict": r.get("verdict"),
            "score": r.get("final_score"),
            "relevance_score": r.get("relevance_score"),
            "procedure_type": r.get("procedure_type"),
            "mission": r.get("mission"),
            "estimated_budget": r.get("estimated_budget"),
            "budget_eur": r.get("budget_eur"),
            "prize_eur": r.get("prize_eur"),
            "teams_shortlisted": r.get("teams_shortlisted"),
            "project_type": r.get("project_type"),
            "program": r.get("program"),
            "required_references": j(r.get("required_references")),
            "eligibility": r.get("eligibility"),
            "blocking_points": j(r.get("blocking_points")),
            "summary_fr": r.get("summary"),
            "summary_en": r.get("summary_en"),
            "summary_es": r.get("summary_es"),
            "cpv_code": r.get("cpv_code"),
            "is_live": True,
            "first_seen": r.get("first_seen") or str(TODAY),
            "last_seen": str(TODAY),
        }
        row = {k: clean(v) for k, v in row.items()}
        for k in ("budget_eur", "prize_eur", "teams_shortlisted", "score", "relevance_score"):
            if row.get(k) is not None:
                try:
                    row[k] = int(float(row[k]))
                except Exception:
                    row[k] = None
        row["required_references"] = row.get("required_references") or []
        row["blocking_points"] = row.get("blocking_points") or []
        rows.append(row)

    # tout ce qui n'est plus dans le run du jour n'est plus "live".
    # Garde-fou : si TED n'a pas été lu jusqu'au bout, ses avis restent en ligne tels quels,
    # sinon une simple coupure de TED ferait disparaître du site tous les avis européens.
    # les avis espagnols (source PLACSP) sont gérés par gbadw_spain.py : on n'y touche pas ici
    scope = "is_live=eq.true&source=neq.PLACSP" if TED_STATE["complete"] else "is_live=eq.true&source=eq.BOAMP"
    if not TED_STATE["complete"]:
        log("Plateforme : TED incomplet aujourd'hui, les avis TED déjà en ligne sont conservés")
    r = HTTP.patch(f"{url}/rest/v1/{PLATFORM_TABLE}?{scope}", headers={**headers, "Prefer": "return=minimal"},
                   json={"is_live": False}, timeout=60)
    log(f"Plateforme : remise à zéro des avis live → {r.status_code}")
    if r.status_code >= 400:
        log(f"  {r.text[:300]}")
        log(f"  → lancer scripts/gbadw_platform.sql dans Supabase pour créer la table {PLATFORM_TABLE}")
        return
    for i in range(0, len(rows), 200):
        r = HTTP.post(f"{url}/rest/v1/{PLATFORM_TABLE}?on_conflict=publication_number",
                      headers={**headers, "Prefer": "resolution=merge-duplicates,return=minimal"},
                      json=rows[i:i + 200], timeout=120)
        if r.status_code == 400 and "title_e" in r.text:
            log("  → colonnes title_en / title_es absentes : relancer scripts/gbadw_platform_v2.sql dans Supabase. Envoi sans les titres traduits.")
            for row in rows:
                row.pop("title_en", None); row.pop("title_es", None)
            r = HTTP.post(f"{url}/rest/v1/{PLATFORM_TABLE}?on_conflict=publication_number",
                          headers={**headers, "Prefer": "resolution=merge-duplicates,return=minimal"},
                          json=rows[i:i + 200], timeout=120)
        log(f"Plateforme : upsert {i}-{i + len(rows[i:i + 200])} → {r.status_code} {r.text[:200]}")
        if r.status_code in (401, 403) or "row-level security" in r.text:
            log("  → la clé SUPABASE_KEY n'a pas le droit d'écrire dans gbadw_tenders.")
            log("    Mettre la clé 'service_role' de Supabase dans le secret GitHub SUPABASE_KEY.")
            raise SystemExit(1)
        r.raise_for_status()


# ===========================================================================
# Main
# ===========================================================================

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-ai", action="store_true")
    ap.add_argument("--no-upload", action="store_true")
    ap.add_argument("--no-cache", action="store_true", help="réanalyser tous les avis")
    ap.add_argument("--source", choices=["all", "boamp", "ted", "spain", "europe"], default="all")
    ap.add_argument("--no-europe", action="store_true", help="ne pas chercher la piste participation hors de France")
    ap.add_argument("--no-spain", action="store_true", help="ne pas lancer le volet Espagne (PLACSP)")
    ap.add_argument("--no-eu", action="store_true", help="ne pas lancer le volet Europe (TED hors France et Espagne)")
    args = ap.parse_args()

    if args.source not in ("spain", "europe"):
        try:
            main_france(args)
        except SystemExit:
            raise
        except Exception as e:
            log(f"Volet France interrompu : {e}")
            if args.no_spain:
                raise
    # Volet Espagne : même pipeline, sorties dans data/espagne/. Une panne ici n'affecte jamais la France.
    if not args.no_spain and args.source in ("all", "spain"):
        try:
            import gbadw_spain
            gbadw_spain.run(sys.modules[__name__], args)
        except Exception as e:
            import traceback
            log(f"Volet Espagne interrompu : {e}")
            log(traceback.format_exc()[-1500:])
    # Volet Europe : TED hors France et Espagne, sorties dans data/europe/. Une panne ici n'affecte rien d'autre.
    if not args.no_eu and args.source in ("all", "europe"):
        try:
            import gbadw_europe
            gbadw_europe.run(sys.modules[__name__], args)
        except Exception as e:
            import traceback
            log(f"Volet Europe interrompu : {e}")
            log(traceback.format_exc()[-1500:])


def main_france(args):
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        open(RUN_LOG, "w").close()
    except Exception:
        pass
    log("====================================")
    log(f"KRIBBL GBADW — {TODAY}")
    log("====================================")
    os.makedirs(DATA_DIR, exist_ok=True)

    rows = []
    if args.source == "boamp":
        TED_STATE["complete"] = False
    if args.source in ("all", "boamp"):
        rows += boamp_to_rows(boamp_fetch())
    if args.source in ("all", "ted"):
        rows += ted_to_rows(ted_fetch())
        if not args.no_europe:
            try:
                rows += ted_to_rows(ted_fetch_participation(), europe=True)
            except Exception as e:
                log(f"TED Europe : piste participation ignorée ({e})")
    for r in rows:
        r.setdefault("track", "")
    log(f"\nTotal brut : {len(rows)}")

    for r in rows:
        r["title"] = re.sub(r"\s+", " ", r["title"]).strip()
        r["buyer_name"] = re.sub(r"\s+", " ", r["buyer_name"]).strip().rstrip(". ")

    kept, reasons = [], {}
    for r in dedupe(rows):
        ok, why, sector, score, matched, ctype = prefilter(r)
        reasons[why] = reasons.get(why, 0) + 1
        if ok:
            r.update({"sector": sector, "prefilter_score": score, "keywords": matched,
                      "contract_type": ctype})
            kept.append(r)
    log("Préfiltre :")
    for k, v in sorted(reasons.items(), key=lambda x: -x[1]):
        log(f"  {v:>5}  {k}")

    if not kept:
        log("Aucun avis retenu.")
        write_rundown(pd.DataFrame(columns=["title", "verdict", "deadline"]))
        return
    pd.DataFrame(kept).drop(columns=["full_text"]).to_csv(PREFILTER_CSV, index=False, encoding="utf-8-sig")
    log(f"\n{len(kept)} avis après préfiltre "
        f"({pd.Series([r['sector'] for r in kept]).value_counts().to_dict()})")

    # cache : on ne réanalyse que les avis jamais vus
    known = {} if (args.no_cache or args.no_ai) else platform_load()
    first_run = not known
    done, todo = [], []
    for r in kept:
        c = known.get(str(r["publication_number"]))
        if c and c.get("verdict") and c.get("verdict") != "ERROR":
            done.append(from_cache(r, c))
        else:
            todo.append(r)
    todo.sort(key=lambda r: (0 if r["sector"] in P.CORE_SECTORS + P.SPECIAL_TRACKS else 1, -r["prefilter_score"]))
    skipped = todo[MAX_LEMAN:]
    todo = todo[:MAX_LEMAN]
    log(f"{len(done)} repris du cache, {len(todo)} nouveaux à analyser"
        + (f", {len(skipped)} reportés au prochain run (plafond {MAX_LEMAN})" if skipped else ""))

    if args.no_ai:
        for r in todo:
            r.update({"verdict": "MAYBE", "typology": r["sector"],
                      "fit": "CORE" if r["sector"] in P.CORE_SECTORS + P.SPECIAL_TRACKS else "PARTNER"})
        analysed = todo
    elif todo:
        model = os.environ.get("LEMAN_MODEL", "gpt-4o")
        light = os.environ.get("LEMAN_MODEL_LIGHT", "gpt-4o-mini")
        analysed = leman_run(todo, model, light)
        analysed = [r for r in analysed if r.get("analysed")] or analysed
    else:
        analysed = []
    for r in analysed:
        r["first_seen"] = str(TODAY)

    df = pd.DataFrame(done + analysed)
    for col in ANALYSIS_FIELDS + ["first_seen", "buyer_profile_uri", "dce_url"]:
        if col not in df.columns:
            df[col] = None
    if not args.no_ai:
        df["title_en"] = df["title_en"].astype(object); df["title_es"] = df["title_es"].astype(object)
        df = translate_titles(df)
    deep = sum(1 for u in df["dce_url"] if isinstance(u, str) and is_deep_link(u))
    log(f"Dossiers de consultation : {deep} liens directs sur {len(df)} avis")
    # au tout premier run, rien n'est "nouveau" : tout vient d'être découvert d'un coup
    df["is_new"] = (df["first_seen"].astype(str) == str(TODAY)) & (not first_run)
    df["sector"] = df["typology"]
    df["relevance_score"] = pd.to_numeric(df["relevance_score"], errors="coerce").fillna(50)
    df["final_score"] = (df["relevance_score"]
                         + df["verdict"].map({"GO": 20, "MAYBE": 5}).fillna(0)
                         - (df["fit"] == "PARTNER") * 15
                         - (df["contract_type"] == "DESIGN_BUILD") * 40).clip(0, 100).round().astype(int)
    df = df.sort_values(["final_score"], ascending=False)

    df.drop(columns=["full_text"], errors="ignore").to_csv(FEED_CSV, index=False, encoding="utf-8-sig")
    log(f"Feed : {FEED_CSV}")
    log(f"Verdicts : {df['verdict'].value_counts().to_dict()}")
    log(f"Groupes : {df['fit'].value_counts().to_dict()}")
    log(f"Typologies : {df['typology'].value_counts().to_dict()}")

    write_rundown(df)

    if not args.no_upload and not args.no_ai:
        platform_upload(df)
        try:
            supabase_upload(df[df["fit"] == "CORE"])   # ancien feed du site : cœur de métier seulement
        except Exception as e:
            log(f"Ancien feed (table tenders) non mis à jour : {e}")

    log("\nTerminé.")


if __name__ == "__main__":
    main()
