"""
KRIBBL — Volet Espagne du pipeline GBADW (Plataforma de Contratación del Sector Público)

Appelé par gbadw_pipeline.py après le volet France. Même logique, mêmes colonnes :
  1. Lecture des deux flux ATOM de la plateforme nationale espagnole :
       - 643  : avis publiés directement sur la plateforme nationale (ministères, Aena, Adif, mairies...)
       - 1044 : avis recopiés depuis les plateformes régionales (Catalogne, Madrid, Pays basque, Navarre...)
     Les flux sont lus du plus récent au plus ancien. Le programme mémorise où il s'est arrêté
     (data/es_state.json, conservé entre deux runs par le cache GitHub) et ne relit ensuite que les nouveautés.
  2. Préfiltre : marchés de services d'architecture / maîtrise d'oeuvre encore ouverts (statut PUB,
     date limite non passée), hors voirie et réseaux.
  3. Classement des critères d'attribution, lus dans les données de l'avis :
       AUTOMATIC   100 % critères automatiques (sans avant-projet)
       MIXED       une part de jugement de valeur (pourcentage calculé)
       COMPETITION concurso de proyectos (projet dessiné)
       UNKNOWN     critères absents des données (souvent les plateformes régionales) : à vérifier
  4. Leman (mêmes champs qu'en France + criteria_note), avec cache sur la table de la plateforme.
  5. Sorties : data/espagne/gbadw_feed.csv, gbadw_prefiltered.csv, gbadw_rundown.md, et upsert Supabase
     (source = PLACSP, identifiants préfixés « ES- »).
"""

import json
import os
import re
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta

import pandas as pd

import gbadw_profile as P

FEEDS = {
    "643": "https://contrataciondelestado.es/sindicacion/sindicacion_643/licitacionesPerfilesContratanteCompleto3.atom",
    "1044": "https://contrataciondelestado.es/sindicacion/sindicacion_1044/PlataformasAgregadasSinMenores.atom",
}
FEED_LABELS = {"643": "plateforme nationale", "1044": "plateformes régionales"}

LOOKBACK_DAYS = int(os.environ.get("ES_LOOKBACK_DAYS", "45"))        # premier run : on remonte 45 jours
TIME_BUDGET_MIN = float(os.environ.get("ES_TIME_BUDGET_MIN", "50"))   # temps maximum de lecture par run
MAX_LEMAN_ES = int(os.environ.get("ES_MAX_LEMAN", "300"))             # nouveaux avis analysés par run
LEMAN_TEXT_CHARS = 6000

PROCEDURES = {
    "1": "Abierto", "2": "Restringido", "3": "Negociado sin publicidad", "4": "Negociado con publicidad",
    "5": "Diálogo competitivo", "6": "Normas internas", "7": "Derivado de acuerdo marco",
    "8": "Concurso de proyectos", "9": "Abierto simplificado", "10": "Asociación para la innovación",
    "13": "Licitación con negociación", "100": "Otros",
}
CONTRACT_TYPES = {"1": "SUMINISTROS", "2": "SERVICIOS", "3": "OBRAS", "21": "GESTION SERVICIOS PUBLICOS",
                  "22": "CONCESION SERVICIOS", "31": "CONCESION OBRAS", "40": "COLABORACION", "7": "ADMINISTRATIVO ESPECIAL",
                  "8": "PRIVADO", "50": "PATRIMONIAL", "999": "OTROS"}

CRITERIA_LABELS = {
    "AUTOMATIC": "100% automatic criteria (no anteproyecto)",
    "MIXED": "Mixed criteria",
    "COMPETITION": "Design competition (concurso de proyectos)",
    "UNKNOWN": "Criteria not in the data: check the tender documents",
}

OUT_DIR = None   # data/espagne, fixé par run()
G = None         # module gbadw_pipeline (outils communs : log, HTTP, normalize, hits, Supabase...)


def log(msg=""):
    G.log(msg)


# ===========================================================================
# 1. Lecture des flux
# ===========================================================================

def _local(tag):
    return tag.rsplit("}", 1)[-1]


def _all(elem, name):
    return [e for e in elem.iter() if _local(e.tag) == name]


def _first(elem, name):
    if elem is None:
        return None
    for e in elem.iter():
        if _local(e.tag) == name:
            return e
    return None


def _txt(elem, name):
    e = _first(elem, name)
    return (e.text or "").strip() if e is not None and e.text else ""


def _child(elem, name):
    if elem is None:
        return None
    for e in list(elem):
        if _local(e.tag) == name:
            return e
    return None


def fetch_page(url, tries=4):
    for attempt in range(tries):
        try:
            r = G.HTTP.get(url, timeout=240)
            if r.status_code == 200 and r.content:
                return ET.fromstring(r.content)
            log(f"    PLACSP HTTP {r.status_code} sur {url[-60:]}")
        except Exception as e:
            log(f"    PLACSP erreur ({attempt + 1}/{tries}) : {str(e)[:160]}")
        time.sleep(10 * (attempt + 1))
    return None


def parse_entry(entry, feed):
    """Une entrée ATOM → dict brut (avant préfiltre). None si l'entrée est illisible."""
    raw_id = ""
    link = ""
    title = ""
    updated = ""
    for c in list(entry):
        n = _local(c.tag)
        if n == "id":
            raw_id = (c.text or "").strip()
        elif n == "link" and not link:
            link = c.get("href") or ""
        elif n == "title":
            title = (c.text or "").strip()
        elif n == "updated":
            updated = (c.text or "").strip()
    if not raw_id:
        return None
    cfs = _first(entry, "ContractFolderStatus")
    status = _txt(cfs, "ContractFolderStatusCode")
    party = _first(cfs, "LocatedContractingParty")
    buyer = ""
    pn = _first(party, "PartyName")
    if pn is not None:
        buyer = _txt(pn, "Name")
    project = _child(cfs, "ProcurementProject") if cfs is not None else None
    if project is None:
        project = _first(cfs, "ProcurementProject")
    ptype = _txt(project, "TypeCode")
    budget = _txt(_first(project, "BudgetAmount"), "TaxExclusiveAmount") or _txt(project, "EstimatedOverallContractAmount")
    cpvs = []
    for c in _all(project, "ItemClassificationCode") if project is not None else []:
        v = (c.text or "").strip()
        if v and v not in cpvs:
            cpvs.append(v)
    loc = _first(project, "RealizedLocation")
    region = _txt(loc, "CountrySubentity")
    city = _txt(loc, "CityName") or _txt(party, "CityName")
    process = _first(cfs, "TenderingProcess")
    proc = _txt(process, "ProcedureCode")
    dl = _first(process, "TenderSubmissionDeadlinePeriod")
    deadline = _txt(dl, "EndDate")
    deadline_time = _txt(dl, "EndTime")

    crits, seen = [], set()
    for c in _all(cfs, "AwardingCriteria") if cfs is not None else []:
        t = _txt(c, "AwardingCriteriaTypeCode").upper()
        d = re.sub(r"\s+", " ", _txt(c, "Description"))[:160]
        w = _txt(c, "WeightNumeric")
        key = (t, d.lower(), w)
        if key in seen:
            continue
        seen.add(key)
        crits.append({"type": t, "desc": d, "weight": w})

    docs = []
    for tag in ("LegalDocumentReference", "TechnicalDocumentReference", "AdditionalDocumentReference"):
        for d in _all(cfs, tag) if cfs is not None else []:
            u = _txt(d, "URI")
            if u and u not in docs:
                docs.append(u)

    summary = ""
    for c in list(entry):
        if _local(c.tag) == "summary":
            summary = (c.text or "").strip()
    requirements = " | ".join(
        re.sub(r"\s+", " ", (d.text or "").strip())[:200]
        for d in _all(cfs, "Description") if d.text and len(d.text.strip()) > 15
    )[:3000] if cfs is not None else ""

    pub_id = "ES-" + raw_id.rstrip("/").rsplit("/", 1)[-1]
    if feed == "1044":
        pub_id = "ES-R" + raw_id.rstrip("/").rsplit("/", 1)[-1]
    return {
        "source": "PLACSP",
        "publication_number": pub_id,
        "title": re.sub(r"\s+", " ", title),
        "buyer_name": re.sub(r"\s+", " ", buyer),
        "updated": updated,
        "publication_date": updated[:10],
        "deadline": deadline[:10],
        "deadline_time": deadline_time[:5],
        "status": status,
        "nature": status,
        "type_marche": CONTRACT_TYPES.get(ptype, ptype),
        "type_code": ptype,
        "procedure": PROCEDURES.get(proc, proc),
        "procedure_code": proc,
        "departement": ", ".join(x for x in [city, region] if x),
        "region": region,
        "cpv_code": " | ".join(cpvs[:6]),
        "estimated_value": budget,
        "url": link,
        "buyer_profile_uri": _txt(party, "BuyerProfileURIID"),
        "dce_url": docs[0] if docs else link,
        "country": "Spain",
        "track": "",
        "feed": feed,
        "criteria": crits,
        "full_text": " | ".join(x for x in [title, summary, requirements] if x),
    }


def crawl(state, deadline_ts):
    """Lit les nouveautés de chaque flux puis poursuit la remontée initiale. Met à jour state en place."""
    tenders = state.setdefault("tenders", {})
    stats = {"pages": 0, "entries": 0, "kept": 0, "closed": 0}

    def absorb(entry, feed):
        stats["entries"] += 1
        row = parse_entry(entry, feed)
        if not row:
            return
        pid = row["publication_number"]
        old = tenders.get(pid)
        if old and old.get("updated", "") >= row["updated"]:
            return                      # on a déjà une version plus récente de cet avis
        if row["status"] != "PUB":
            if old:
                tenders.pop(pid, None)   # l'avis n'est plus ouvert aux candidatures
                stats["closed"] += 1
            return
        ok, why = is_architecture(row)
        if not ok:
            if old:
                tenders.pop(pid, None)
            return
        row["prefilter_reason"] = why
        tenders[pid] = row
        stats["kept"] += 1

    def walk(feed, url, stop_updated=None, stop_date=None, label=""):
        """Lit les pages à partir de url. S'arrête au déjà-vu, à la date butoir ou au temps max.
        Retourne (url de la page suivante si interrompu par le temps, plus récent 'updated' vu)."""
        newest = None
        while url:
            if time.time() > deadline_ts:
                return url, newest
            root = fetch_page(url)
            if root is None:
                return url, newest      # on reprendra ici au prochain run
            stats["pages"] += 1
            entries = [e for e in list(root) if _local(e.tag) == "entry"]
            reached = False
            for e in entries:
                upd = ""
                for c in list(e):
                    if _local(c.tag) == "updated":
                        upd = (c.text or "").strip()
                if newest is None or upd > newest:
                    newest = upd
                if stop_updated and upd and upd <= stop_updated:
                    reached = True
                    continue
                absorb(e, feed)
            last_upd = ""
            if entries:
                for c in list(entries[-1]):
                    if _local(c.tag) == "updated":
                        last_upd = (c.text or "").strip()
            if stats["pages"] % 10 == 0:
                log(f"  PLACSP {label} : {stats['pages']} pages, jusqu'au {last_upd[:16]}, {len(tenders)} avis retenus")
            if reached:
                return None, newest
            if stop_date and last_upd and last_upd[:10] < stop_date:
                return None, newest
            nxt = None
            for c in list(root):
                if _local(c.tag) == "link" and c.get("rel") == "next":
                    nxt = c.get("href")
            url = nxt
        return None, newest

    for feed, head in FEEDS.items():
        fs = state.setdefault("feeds", {}).setdefault(feed, {})
        label = FEED_LABELS[feed]
        # a) nouveautés depuis le dernier run
        if fs.get("head_seen"):
            log(f"PLACSP {label} : nouveautés depuis {fs['head_seen'][:16]}")
            rest, newest = walk(feed, head, stop_updated=fs["head_seen"], label=label)
            if newest and newest > fs["head_seen"] and rest is None:
                fs["head_seen"] = newest
            elif rest is not None:
                log(f"PLACSP {label} : nouveautés lues en partie (temps maximum atteint), reprise au prochain run")
        # b) remontée initiale (premier run), éventuellement répartie sur plusieurs runs
        if not fs.get("head_seen") and not fs.get("backfill_next"):
            fs["backfill_next"] = head
            fs["backfill_until"] = (G.TODAY - timedelta(days=LOOKBACK_DAYS)).isoformat()
            fs["head_pending"] = True
        if fs.get("backfill_next"):
            log(f"PLACSP {label} : remontée jusqu'au {fs['backfill_until']}")
            rest, newest = walk(feed, fs["backfill_next"], stop_date=fs["backfill_until"], label=label)
            if fs.pop("head_pending", False) and newest:
                fs["head_seen"] = newest
            fs["backfill_next"] = rest
            if rest:
                log(f"PLACSP {label} : remontée interrompue (temps maximum), elle continuera au prochain run")
            else:
                log(f"PLACSP {label} : remontée terminée")
    state["complete"] = not any(f.get("backfill_next") for f in state["feeds"].values())
    return stats


# ===========================================================================
# 2. Préfiltre et critères
# ===========================================================================

def is_architecture(row):
    title_n = G.normalize(row["title"])
    text_n = G.normalize(row["full_text"][:2500])
    cpvs = [c.strip() for c in row["cpv_code"].split("|") if c.strip()]
    if row["type_code"] == "1":
        return False, "suministros"
    arch_cpv = any(c.startswith(P.ES_ARCHITECTURE_CPV_PREFIXES) for c in cpvs)
    mission = G.hits(title_n, P.ES_MISSION_TERMS)
    if not (arch_cpv or mission):
        return False, "sin misión de arquitectura"
    if G.hits(title_n, P.ES_TITLE_EXCLUSIONS) and not G.hits(title_n, P.ES_BUILDING_TERMS):
        return False, "infraestructura / no edificación"
    if row["type_code"] == "3" and not G.hits(text_n, P.ES_DESIGN_BUILD_TERMS):
        return False, "obras sin redacción de proyecto"
    return True, "ok"


def classify_criteria(row):
    """Retourne (classe, part de jugement de valeur en %, texte lisible)."""
    title_n = G.normalize(row["title"])
    if row.get("procedure_code") == "8" or G.hits(title_n, ["concurso de proyectos", "concurs de projectes"]):
        return "COMPETITION", None, "Concurso de proyectos"
    crits = row.get("criteria") or []
    if not crits:
        return "UNKNOWN", None, ""
    total = subj = 0.0
    for c in crits:
        try:
            w = float(str(c.get("weight") or 0).replace(",", "."))
        except ValueError:
            w = 0.0
        total += w
        if c.get("type") == "SUBJ":
            subj += w
    types = {c.get("type") for c in crits}
    pct = round(100 * subj / total) if total else (100 if "SUBJ" in types else 0)
    note = "; ".join(f"{'auto' if c.get('type') == 'OBJ' else 'judgement'} {c.get('weight') or '?'}: {c.get('desc')[:60]}"
                     for c in crits[:8])
    if types <= {"OBJ"}:
        return "AUTOMATIC", 0, note
    return "MIXED", pct, note


# ===========================================================================
# 3. Leman (Espagne)
# ===========================================================================

def leman_prompt_es(row):
    refs = "\n".join(
        f"- {r.get('name')} ({r.get('type')}, {r.get('location')}, {r.get('year')}, {r.get('role', '')})"
        for r in P.REFERENCES)
    return f"""Tu es Leman, analyste des marchés publics espagnols pour UNE agence d'architecture madrilène.

=== AGENCE ===
{P.AGENCY['name']} (Madrid), fondée par {P.AGENCY['founders']}. Spécialité : {P.AGENCY['specialty']}.
En Espagne, l'agence est établie et inscrite au COAM : elle peut être mandataire directement, sans partenaire.
Ce que l'agence cherche ici : des marchés de rédaction de projet et de direction des travaux qu'elle peut remporter
SANS produire d'avant-projet (anteproyecto), donc jugés sur des critères automatiques (prix, délais, expérience, engagements chiffrés).
Cœur de métier : bâtiments de transport (gares, aéroports, pôles d'échanges), bâtiments industriels et de maintenance, santé.
Autres typologies : à signaler aussi (équipements publics, écoles, logements, culture...).

Références :
{refs}

=== AVIS (Plataforma de Contratación del Sector Público) ===
Titre : {row['title']}
Acheteur : {row['buyer_name']}
Lieu : {row['departement']}
Type de contrat : {row['type_marche']} — Procédure : {row['procedure']}
CPV : {row['cpv_code']}
Budget (HT) : {row['estimated_value'] or 'non indiqué'}
Date limite : {row['deadline']} {row.get('deadline_time', '')}
Critères d'attribution (OBJ = automatique, SUBJ = jugement de valeur) :
{json.dumps(row.get('criteria') or [], ensure_ascii=False)[:1500]}

Texte :
{row['full_text'][:LEMAN_TEXT_CHARS]}

=== RÉPONSE ===
Réponds UNIQUEMENT avec un objet JSON :
{{
  "contract_type": "ARCHITECT_LED" | "STUDY" | "DESIGN_BUILD" | "OTHER",
  "team_lead": "architecte | entreprise de travaux | bureau d'études | inconnu",
  "architect_mission": true | false,
  "verdict": "GO" | "MAYBE" | "NO",
  "relevance_score": 0-100,
  "typology": "TRANSPORT" | "MAINTENANCE" | "HEALTH" | "EDUCATION" | "HOUSING" | "SPORT" | "CULTURE" | "PUBLIC_OFFICES" | "HERITAGE" | "COMMERCE_TOURISM" | "URBAN_LANDSCAPE" | "INSPECTION" | "OTHER",
  "project_type": "type de bâtiment, court",
  "program": "programme en une phrase",
  "location": "ville (province)",
  "procedure_type": "abierto | abierto simplificado | restringido | negociado | concurso de proyectos | otro",
  "mission": "mission demandée (ex : proyecto básico y de ejecución + dirección de obra)",
  "estimated_budget": "montant si indiqué, sinon null",
  "budget_eur": montant du marché en euros HT (nombre entier) ou null,
  "requires_design_proposal": true si un avant-projet, une esquisse ou une proposition dessinée est demandé, false sinon, null si on ne sait pas,
  "required_references": ["solvabilité technique / références exigées"],
  "blocking_points": ["points bloquants concrets"],
  "summary_en": "2-3 phrases en ANGLAIS pour Pablo : le projet, ce qui est demandé, pourquoi c'est (ou non) pour GBADW",
  "summary_fr": "même chose en français",
  "summary_es": "même chose en espagnol",
  "title_en": "titre traduit en anglais, court"
}}"""


def leman_one_es(row, model):
    from openai import OpenAI
    client = OpenAI(api_key=os.environ["OPENAI_API_KEY"])
    result = {}
    for attempt in range(6):
        if G.NO_CREDIT["hit"]:
            break
        try:
            resp = client.chat.completions.create(
                model=model, temperature=0, response_format={"type": "json_object"},
                messages=[{"role": "user", "content": leman_prompt_es(row)}])
            result = json.loads(resp.choices[0].message.content)
            break
        except Exception as e:
            msg = str(e)
            if "insufficient_quota" in msg or "credit_balance" in msg:
                G.NO_CREDIT["hit"] = True
                break
            time.sleep(min(60, 4 * (attempt + 1)))
    m = dict(row)
    typology = str(result.get("typology") or "OTHER").upper()
    if typology not in P.TYPOLOGY_LABELS:
        typology = "OTHER"
    ctype = str(result.get("contract_type") or "").upper()
    if ctype not in P.CONTRACT_LABELS:
        ctype = "DESIGN_BUILD" if row["type_code"] == "3" else "ARCHITECT_LED"
    if row["type_code"] == "3":
        ctype = "DESIGN_BUILD"
    arch = result.get("architect_mission")
    verdict = str(result.get("verdict") or "").upper()
    if arch is False:
        verdict = "NO"
    elif verdict not in ("GO", "MAYBE", "NO"):
        verdict = "MAYBE"
    if not result:
        verdict = "ERROR"
    fit = "NO" if verdict == "NO" else ("CORE" if typology in P.CORE_SECTORS else "PARTNER")

    def _int(v):
        try:
            return int(float(str(v).replace(" ", "").replace(",", ".")))
        except Exception:
            return None

    budget = _int(result.get("budget_eur")) or _int(row.get("estimated_value"))
    m.update({
        "contract_type": ctype, "team_lead": result.get("team_lead"), "verdict": verdict, "fit": fit,
        "typology": typology, "relevance_score": result.get("relevance_score"),
        "project_type": result.get("project_type"), "program": result.get("program"),
        "location": result.get("location") or row["departement"], "procedure_type": result.get("procedure_type") or row["procedure"],
        "mission": result.get("mission"), "estimated_budget": result.get("estimated_budget"),
        "budget_eur": budget, "prize_eur": None, "teams_shortlisted": None, "deadline_type": "offres",
        "required_references": json.dumps(result.get("required_references") or [], ensure_ascii=False),
        "eligibility": "Spain: GBADW can bid directly as lead",
        "blocking_points": json.dumps(result.get("blocking_points") or [], ensure_ascii=False),
        "requires_design_proposal": result.get("requires_design_proposal"),
        "summary_en": result.get("summary_en"), "summary_es": result.get("summary_es"),
        "summary": result.get("summary_fr"), "title_en": result.get("title_en"), "title_es": row["title"],
        "analysed": bool(result),
    })
    return m


def leman_run_es(rows):
    from concurrent.futures import ThreadPoolExecutor
    model = os.environ.get("LEMAN_MODEL", "gpt-4o")
    light = os.environ.get("LEMAN_MODEL_LIGHT", "gpt-4o-mini")

    def work(args):
        i, r = args
        core = G.hits(G.normalize(r["title"]), P.ES_CORE_TERMS)
        log(f"  Leman ES {i}/{len(rows)} {r['title'][:70]}")
        return leman_one_es(r, model if core else light)

    with ThreadPoolExecutor(max_workers=4) as ex:
        return list(ex.map(work, enumerate(rows, 1)))


# ===========================================================================
# 4. Sorties
# ===========================================================================

def _entry_lines(r, lines):
    dl = r.get("deadline") or "?"
    left = G.days_left(dl)
    crit = r.get("criteria_class")
    pct = r.get("judgement_pct")
    crit_s = CRITERIA_LABELS.get(crit, crit)
    if crit == "MIXED" and pct is not None and not pd.isna(pct):
        crit_s = f"Mixed criteria: {int(pct)}% value judgement"
    title = r.get("title_en") if isinstance(r.get("title_en"), str) and r.get("title_en") else r["title"]
    tag = "DESIGN-AND-BUILD" if r.get("contract_type") == "DESIGN_BUILD" else ("GO" if r.get("verdict") == "GO" else "To study")
    new = " · NEW" if r.get("is_new") is True else ""
    lines.append(f"### [{tag}]{new} {title}")
    lines.append(f"- **Original title:** {r['title']}")
    lines.append(f"- **Criteria:** {crit_s}")
    if isinstance(r.get("criteria_note"), str) and r["criteria_note"]:
        lines.append(f"  - {r['criteria_note']}")
    if r.get("requires_design_proposal") is True:
        lines.append("- **Watch out:** Leman reads a design proposal in the requirements")
    lines.append(f"- **Typology:** {P.TYPOLOGY_LABELS.get(r.get('typology'), r.get('typology'))}")
    lines.append(f"- **Client:** {r['buyer_name']}, {r.get('departement') or r.get('location') or ''}")
    meta = [x for x in [G._s(r.get("procedure")), G._s(r.get("mission"))] if x]
    if meta:
        lines.append(f"- **Procedure:** {' / '.join(meta)}")
    if G._money(r.get("budget_eur")):
        lines.append(f"- **Contract value:** {G._money(r.get('budget_eur'))} excl. VAT")
    lines.append(f"- **Deadline:** {dl}" + (f" {r.get('deadline_time')}" if r.get("deadline_time") else "")
                 + (f" ({left} days left)" if left is not None else ""))
    if G._s(r.get("summary_en")):
        lines.append(f"- {r['summary_en']}")
    try:
        blocks = json.loads(r.get("blocking_points") or "[]")
    except Exception:
        blocks = []
    if blocks:
        lines.append(f"- **Watch out:** {'; '.join(str(b) for b in blocks)}")
    lines.append(f"- Notice: {r['url']}")
    if r.get("dce_url") and r.get("dce_url") != r.get("url"):
        lines.append(f"- Documents: {r['dce_url']}")
    lines.append("")


def write_rundown_es(df, state, stats):
    path = os.path.join(OUT_DIR, "gbadw_rundown.md")
    lines = [f"# Architecture tenders in Spain: {G.TODAY.strftime('%d %B %Y')}", "",
             "Source: Plataforma de Contratación del Sector Público (national platform and regional platforms). "
             "Open services tenders for design and site supervision. Sorted by award criteria: first the ones that "
             "can be won without an anteproyecto (100% automatic criteria).", ""]
    if not state.get("complete"):
        lines += ["> **Partial scan:** the first reading of the last weeks is not finished yet. "
                  "It will continue at the next run.", ""]
    keep = df[df["verdict"].isin(["GO", "MAYBE"])] if not df.empty else df
    if keep.empty:
        lines.append("_No relevant open tender today._")
        open(path, "w", encoding="utf-8").write("\n".join(lines))
        return
    groups = [
        ("No anteproyecto: 100% automatic criteria", keep[(keep["criteria_class"] == "AUTOMATIC") & (keep["contract_type"] != "DESIGN_BUILD")]),
        ("Mixed criteria, value judgement 25% or less", keep[(keep["criteria_class"] == "MIXED") & (keep["judgement_pct"].fillna(100) <= 25) & (keep["contract_type"] != "DESIGN_BUILD")]),
        ("Mixed criteria, value judgement above 25%", keep[(keep["criteria_class"] == "MIXED") & (keep["judgement_pct"].fillna(100) > 25) & (keep["contract_type"] != "DESIGN_BUILD")]),
        ("Criteria to check (regional platforms)", keep[(keep["criteria_class"] == "UNKNOWN") & (keep["contract_type"] != "DESIGN_BUILD")]),
        ("Design competitions (concurso de proyectos)", keep[(keep["criteria_class"] == "COMPETITION") & (keep["contract_type"] != "DESIGN_BUILD")]),
        ("Design-and-build (works contract including the project)", keep[keep["contract_type"] == "DESIGN_BUILD"]),
    ]
    counts = ", ".join(f"**{len(g)}** {name.split(':')[0].lower()}" for name, g in groups if len(g))
    lines += [f"{len(keep)} relevant open tenders: {counts}.", ""]
    lines += ["## Overview by deadline", "", "| Deadline | Criteria | Typology | Project | Client | Value |", "|---|---|---|---|---|---|"]
    ov = keep.assign(_d=pd.to_datetime(keep["deadline"], errors="coerce")).sort_values("_d")
    for _, r in ov.iterrows():
        c = r.get("criteria_class")
        cs = {"AUTOMATIC": "Automatic", "UNKNOWN": "To check", "COMPETITION": "Competition"}.get(c, f"Mixed {int(r['judgement_pct'])}%" if not pd.isna(r.get("judgement_pct")) else "Mixed")
        t = (r.get("title_en") if isinstance(r.get("title_en"), str) and r.get("title_en") else r["title"]).replace("|", "/")[:90]
        lines.append(f"| {r.get('deadline') or '?'} | {cs} | {P.TYPOLOGY_LABELS.get(r.get('typology'), r.get('typology'))} | "
                     f"[{t}]({r['url']}) | {str(r['buyer_name']).replace('|', '/')[:40]} | {G._money(r.get('budget_eur'))} |")
    lines.append("")
    for name, g in groups:
        if g.empty:
            continue
        lines += [f"# {name} ({len(g)})", ""]
        g = g.assign(_c=(~g["typology"].isin(P.CORE_SECTORS)).astype(int),
                     _d=pd.to_datetime(g["deadline"], errors="coerce")).sort_values(["_c", "_d"])
        for _, r in g.iterrows():
            _entry_lines(r, lines)
    lines += ["---", f"_Scan: {stats.get('pages', 0)} pages read today, {stats.get('entries', 0)} notices checked._"]
    open(path, "w", encoding="utf-8").write("\n".join(lines))
    log(f"Récap Espagne : {path}")


def platform_upload_es(df):
    url, headers = G._sb()
    if not url or df.empty:
        return
    rows = []
    for _, r in df.iterrows():
        def j(v):
            try:
                return json.loads(v) if isinstance(v, str) else []
            except Exception:
                return []
        row = {
            "publication_number": r["publication_number"], "source": "PLACSP", "title": r["title"],
            "title_en": r.get("title_en"), "title_es": r["title"], "buyer_name": r["buyer_name"],
            "location": r.get("location"), "departement": r.get("departement"), "url": r["url"],
            "dce_url": r.get("dce_url") or r["url"], "platform": "PLACSP",
            "publication_date": r.get("publication_date") or None, "deadline": r.get("deadline") or None,
            "deadline_type": "offres", "typology": r.get("typology"), "fit": r.get("fit"),
            "contract_type": r.get("contract_type"), "team_lead": r.get("team_lead"), "verdict": r.get("verdict"),
            "score": r.get("final_score"), "relevance_score": r.get("relevance_score"),
            "procedure_type": r.get("procedure"), "mission": r.get("mission"),
            "estimated_budget": f"{CRITERIA_LABELS.get(r.get('criteria_class'), '')}"
                                + (f" ({int(r['judgement_pct'])}% value judgement)" if r.get("criteria_class") == "MIXED" and not pd.isna(r.get("judgement_pct")) else ""),
            "budget_eur": r.get("budget_eur"), "project_type": r.get("project_type"), "program": r.get("program"),
            "required_references": j(r.get("required_references")), "eligibility": r.get("eligibility"),
            "blocking_points": j(r.get("blocking_points")), "summary_fr": r.get("summary"),
            "summary_en": r.get("summary_en"), "summary_es": r.get("summary_es"), "cpv_code": r.get("cpv_code"),
            "is_live": True, "first_seen": r.get("first_seen") or str(G.TODAY), "last_seen": str(G.TODAY),
        }
        row = {k: G.clean(v) for k, v in row.items()}
        for k in ("budget_eur", "score", "relevance_score"):
            if row.get(k) is not None:
                try:
                    row[k] = int(float(row[k]))
                except Exception:
                    row[k] = None
        row["required_references"] = row.get("required_references") or []
        row["blocking_points"] = row.get("blocking_points") or []
        rows.append(row)
    r = G.HTTP.patch(f"{url}/rest/v1/{G.PLATFORM_TABLE}?is_live=eq.true&source=eq.PLACSP",
                     headers={**headers, "Prefer": "return=minimal"}, json={"is_live": False}, timeout=60)
    log(f"Plateforme ES : remise à zéro des avis live → {r.status_code}")
    for i in range(0, len(rows), 200):
        r = G.HTTP.post(f"{url}/rest/v1/{G.PLATFORM_TABLE}?on_conflict=publication_number",
                        headers={**headers, "Prefer": "resolution=merge-duplicates,return=minimal"},
                        json=rows[i:i + 200], timeout=120)
        log(f"Plateforme ES : upsert {i}-{i + len(rows[i:i + 200])} → {r.status_code} {r.text[:200]}")


# ===========================================================================
# Main
# ===========================================================================

def run(pipeline_module, args):
    global G, OUT_DIR
    G = pipeline_module
    OUT_DIR = os.path.join(G.DATA_DIR, "espagne")
    os.makedirs(OUT_DIR, exist_ok=True)
    state_path = os.path.join(G.DATA_DIR, "es_state.json")
    t0 = time.time()
    log("\n====================================")
    log(f"ESPAGNE (PLACSP) — {G.TODAY}")
    log("====================================")

    try:
        state = json.load(open(state_path, encoding="utf-8"))
        log(f"Mémoire : {len(state.get('tenders', {}))} avis ouverts déjà connus")
    except Exception:
        state = {}
        log("Mémoire vide : premier run, remontée sur les dernières semaines")

    stats = crawl(state, t0 + TIME_BUDGET_MIN * 60)

    # on retire ce qui est échu
    today = G.TODAY.isoformat()
    tenders = state.get("tenders", {})
    for pid in [p for p, r in tenders.items() if r.get("deadline") and r["deadline"] < today]:
        tenders.pop(pid, None)
    json.dump(state, open(state_path, "w", encoding="utf-8"), ensure_ascii=False)
    log(f"PLACSP : {stats['pages']} pages lues, {stats['entries']} avis vus, {len(tenders)} avis d'architecture ouverts"
        + ("" if state.get("complete") else " (remontée initiale pas terminée)"))

    rows = []
    for r in tenders.values():
        dl = G.parse_date(r.get("deadline"))
        if dl and (dl - G.TODAY).days < 2:
            continue
        cls, pct, note = classify_criteria(r)
        rows.append({**r, "criteria_class": cls, "judgement_pct": pct, "criteria_note": note})
    if not rows:
        write_rundown_es(pd.DataFrame(), state, stats)
        return
    pre = pd.DataFrame(rows).drop(columns=["full_text", "criteria"], errors="ignore")
    pre.to_csv(os.path.join(OUT_DIR, "gbadw_prefiltered.csv"), index=False, encoding="utf-8-sig")

    known = {} if (args.no_ai or args.no_cache) else G.platform_load()
    done, todo = [], []
    for r in rows:
        c = known.get(r["publication_number"])
        if c and c.get("verdict") and c.get("verdict") != "ERROR":
            m = G.from_cache(r, c)
            m["title_es"] = r["title"]
            done.append(m)
        else:
            todo.append(r)
    todo.sort(key=lambda r: ({"AUTOMATIC": 0, "MIXED": 1, "UNKNOWN": 2, "COMPETITION": 3}.get(r["criteria_class"], 4), r.get("deadline") or ""))
    later = todo[MAX_LEMAN_ES:]
    todo = todo[:MAX_LEMAN_ES]
    log(f"Leman ES : {len(done)} repris du cache, {len(todo)} à analyser" + (f", {len(later)} reportés" if later else ""))
    if args.no_ai:
        analysed = [{**r, "verdict": "MAYBE", "fit": "PARTNER", "typology": "OTHER", "contract_type": "DESIGN_BUILD" if r["type_code"] == "3" else "ARCHITECT_LED"} for r in todo]
    else:
        analysed = [r for r in leman_run_es(todo) if r.get("analysed")] if todo else []
    for r in analysed:
        r["first_seen"] = str(G.TODAY)

    df = pd.DataFrame(done + analysed)
    for col in G.ANALYSIS_FIELDS + ["first_seen", "requires_design_proposal"]:
        if col not in df.columns:
            df[col] = None
    df["is_new"] = df["first_seen"].astype(str) == str(G.TODAY)
    df["relevance_score"] = pd.to_numeric(df["relevance_score"], errors="coerce").fillna(50)
    bonus = df["criteria_class"].map({"AUTOMATIC": 20, "MIXED": 5, "UNKNOWN": 0, "COMPETITION": -10}).fillna(0)
    df["final_score"] = (df["relevance_score"] + bonus + df["verdict"].map({"GO": 10, "MAYBE": 0}).fillna(0)
                         - (df["contract_type"] == "DESIGN_BUILD") * 30).clip(0, 100).round().astype(int)
    df = df.sort_values("final_score", ascending=False)
    df.drop(columns=["full_text", "criteria"], errors="ignore").to_csv(
        os.path.join(OUT_DIR, "gbadw_feed.csv"), index=False, encoding="utf-8-sig")
    log(f"Feed Espagne : {len(df)} avis, verdicts {df['verdict'].value_counts().to_dict()}, "
        f"critères {df['criteria_class'].value_counts().to_dict()}")
    write_rundown_es(df, state, stats)

    if not args.no_upload and not args.no_ai:
        try:
            platform_upload_es(df)
        except Exception as e:
            log(f"Plateforme ES non mise à jour : {e}")
