#!/usr/bin/env python3
"""
KB Publicera MCP-server

Ger AI-assistenter tillgång till öppet tillgängliga svenska vetenskapliga tidskrifter
via OAI-PMH från KB:s Publicera-plattform.

Verktyg:
    publicera_lista_tidskrifter  — översikt över indexerade tidskrifter
    publicera_sok                — fritextsökning i cachad data (titel + abstrakt)
    publicera_hamta_artikel      — hämtar fulltext on demand (XML > HTML > EPUB > PDF)

Konfiguration: se config.example.env
Transport: stdio eller http, väljs med MCP_TRANSPORT (se mcp_transport.py)
"""

import contextlib
import json
import logging
import os
import re
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime
from io import BytesIO
from pathlib import Path
from typing import Annotated, TypedDict

from dotenv import load_dotenv
from pydantic import Field

_SCRIPT_DIR = Path(__file__).parent.resolve()
# .env läses före allt annat: servern ärver inte klientens shell-miljö, och
# konfigurationen nedan läses vid modulinläsning.
load_dotenv(_SCRIPT_DIR / ".env")

from mcp.server.mcpserver import MCPServer  # noqa: E402
from mcp.server.mcpserver.exceptions import ToolError  # noqa: E402

from mcp_annotationer import CACHE_HINTAR, LASNING_DB, LASNING_EXTERN  # noqa: E402
from mcp_transport import starta  # noqa: E402

log = logging.getLogger(__name__)
logging.basicConfig(level=logging.INFO, format="%(asctime)s  %(levelname)-8s  %(message)s", datefmt="%H:%M:%S")

# ---------------------------------------------------------------------------
# Konfiguration
# ---------------------------------------------------------------------------

DATABASE_URL = os.getenv("DATABASE_URL", "")
_ddk_ravar = os.getenv("PUBLICERA_DDK_FILTER", "")
DDK_FILTER: list[str] = [c.strip() for c in _ddk_ravar.split(",") if c.strip()]

PUBLICERA_BASE = "https://publicera.kb.se"
HTTP_TIMEOUT = int(os.getenv("PUBLICERA_TIMEOUT", "30"))
HTTP_PAUS = float(os.getenv("PUBLICERA_PAUS_SEKUNDER", "0.5"))

# Publicera har botskyddet Anubis framför sajten. Det släpper igenom en ärlig,
# identifierbar klient men utmanar webbläsarlika User-Agents, så strängen
# nedan ska förbli projektets egen och aldrig efterlikna en webbläsare.
PUBLICERA_USER_AGENT = (
    "mcp-for-kb-publicera/3.0 (+https://github.com/MagnusKolsjo/mcp-for-kb-publicera)"
)

# Query-expansion (valfritt)
QUERY_EXPANSION_ENABLED     = os.getenv("QUERY_EXPANSION_ENABLED", "false").lower() == "true"
QUERY_EXPANSION_BASE_URL    = os.getenv("QUERY_EXPANSION_BASE_URL",  "")
QUERY_EXPANSION_API_KEY     = os.getenv("QUERY_EXPANSION_API_KEY",   "")
QUERY_EXPANSION_MODEL       = os.getenv("QUERY_EXPANSION_MODEL",     "")
QUERY_EXPANSION_PROMPT_FILE = os.getenv(
    "QUERY_EXPANSION_PROMPT_FILE",
    str(_SCRIPT_DIR / "prompts" / "expansion_prompt.txt"),
)

# Prioriteringsordning: bäst för textextraktion först
FORMAT_PRIORITET = [
    "application/xml",
    "text/xml",
    "text/html",
    "application/epub+zip",
    "application/pdf",
]

NS_OAI = "http://www.openarchives.org/OAI/2.0/"
NS_DC = "http://purl.org/dc/elements/1.1/"
NS_OAI_DC = "http://www.openarchives.org/OAI/2.0/oai_dc/"

# ---------------------------------------------------------------------------
# Databashjälpare
# ---------------------------------------------------------------------------

_ARRAY_KOLUMNER = {"forfattare", "amnesord"}


def _ar_postgres() -> bool:
    return DATABASE_URL.startswith("postgresql")


def _hamta_db():
    """Öppnar databasanslutning — PostgreSQL eller SQLite beroende på DATABASE_URL."""
    if _ar_postgres():
        import psycopg2
        import psycopg2.extras
        return psycopg2.connect(DATABASE_URL, cursor_factory=psycopg2.extras.RealDictCursor)
    else:
        db_fil = DATABASE_URL.replace("sqlite:///", "") or "publicera_kb_cache.db"
        if not os.path.isabs(db_fil):
            db_fil = str(_SCRIPT_DIR / db_fil)
        conn = sqlite3.connect(db_fil)
        conn.row_factory = sqlite3.Row
        return conn


@contextlib.contextmanager
def _cursor(conn):
    """Kontexthanterare för databascursor (PostgreSQL och SQLite)."""
    if _ar_postgres():
        with conn.cursor() as cur:
            yield cur
    else:
        cur = conn.cursor()
        try:
            yield cur
        finally:
            cur.close()


def _prefix(tabell: str) -> str:
    """Returnerar fullt kvalificerat tabellnamn (med schema-prefix för PostgreSQL)."""
    return f"publicera_kb.{tabell}" if _ar_postgres() else tabell


def _till_db_lista(lista: list) -> object:
    """Serialiserar en lista för databas-insert: list för PG, JSON-sträng för SQLite."""
    if _ar_postgres():
        return lista or []
    return json.dumps(lista or [], ensure_ascii=False)


def _normalisera_rad(row) -> dict | None:
    """Konverterar en databasrad till dict med rätt typer (listor för array-kolumner)."""
    if row is None:
        return None
    d = dict(row)
    if not _ar_postgres():
        for kol in _ARRAY_KOLUMNER:
            if kol in d and isinstance(d[kol], str):
                try:
                    d[kol] = json.loads(d[kol]) if d[kol] else []
                except (json.JSONDecodeError, TypeError):
                    d[kol] = []
    return d


def _ar_databasfel(fel: Exception) -> bool:
    """Sant om undantaget kommer från databasdrivrutinen och inte från koden."""
    if isinstance(fel, sqlite3.Error):
        return True
    if _ar_postgres():
        import psycopg2
        return isinstance(fel, psycopg2.Error)
    return False


@contextlib.contextmanager
def _anslutning():
    """
    Per-anrops-anslutning för verktygen.

    Databasfel översätts till ToolError: annars får klienten bara ett
    orsakslöst "Error executing tool", och det går inte att skilja en
    nedstängd databas från en bugg. Detaljerna loggas på stderr, eftersom
    drivrutinens meddelande kan innehålla värdnamn och användarnamn.
    """
    try:
        conn = _hamta_db()
    except Exception as fel:
        log.error("Databasanslutningen misslyckades: %s", fel)
        raise ToolError(
            "Databasen kan inte nås. Kontrollera DATABASE_URL och att "
            "databasservern är igång."
        ) from fel
    try:
        yield conn
    except Exception as fel:
        if not _ar_databasfel(fel):
            raise
        log.error("Databasfrågan misslyckades: %s", fel)
        raise ToolError(
            "Databasfrågan misslyckades. Har tidskrifterna inventerats och "
            "metadata synkats (01_inventera_tidskrifter.py --spara-db och "
            "02_synka_metadata.py)?"
        ) from fel
    finally:
        conn.close()


def expandera_fraga(query: str) -> list[str]:
    """
    Expandera söktermen med flerspråkiga ekvivalenter via ett valfritt LLM-anrop.

    Returnerar en lista med kompletterande söktermer på svenska, engelska,
    franska, tyska, bokmål, nynorsk och danska — eller tom lista om
    query-expansion är inaktiverat eller misslyckas.

    Aktiveras via QUERY_EXPANSION_ENABLED=true i .env. Stöder alla
    OpenAI-kompatibla endpoints — konfigurera QUERY_EXPANSION_BASE_URL,
    QUERY_EXPANSION_API_KEY och QUERY_EXPANSION_MODEL.

    Promptfilen (prompts/expansion_prompt.txt) kan redigeras fritt för att
    anpassa expansionen till specifikt material eller ämnesområde.
    """
    if not QUERY_EXPANSION_ENABLED:
        return []

    prompt_path = Path(QUERY_EXPANSION_PROMPT_FILE)
    if not prompt_path.exists():
        log.warning("Promptfil för query-expansion saknas: %s", prompt_path)
        return []

    try:
        from openai import OpenAI

        prompt_template = prompt_path.read_text(encoding="utf-8")
        prompt = prompt_template.format(query=query)

        client = OpenAI(
            base_url=QUERY_EXPANSION_BASE_URL or None,
            api_key=QUERY_EXPANSION_API_KEY or "placeholder",
        )
        response = client.chat.completions.create(
            model=QUERY_EXPANSION_MODEL,
            messages=[{"role": "user", "content": prompt}],
            max_tokens=150,
            temperature=0.1,
        )
        raw   = response.choices[0].message.content.strip()
        terms = [t.strip() for t in raw.split(",") if t.strip()]
        log.info("Query-expansion: %r → %s", query, terms)
        return terms[:10]

    except Exception as exc:
        log.warning("Query-expansion misslyckades (fortsätter utan): %s", exc)
        return []


def ensure_schema(conn) -> None:
    """
    Skapar och migrerar databasens schema.

    Bas-schemat (v1.0.0) ändras inte efter publicering.
    Alla schemaändringar görs som tydliga migration-block.
    """
    # === Bas-schema (v1.0.0 — ändra inte efter publicering) ==================
    with _cursor(conn) as cur:
        if _ar_postgres():
            cur.execute("CREATE SCHEMA IF NOT EXISTS publicera_kb")
            cur.execute("""
                CREATE TABLE IF NOT EXISTS publicera_kb.tidskrift (
                    spec          TEXT PRIMARY KEY,
                    namn          TEXT NOT NULL,
                    ddk_avdelning TEXT,
                    ddk_kod       TEXT,
                    sao_amnesord  TEXT[],
                    antal_poster  INTEGER,
                    synkad        BOOLEAN DEFAULT FALSE,
                    uppdaterad    TIMESTAMPTZ DEFAULT NOW()
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS publicera_kb.artikel (
                    oai_id          TEXT PRIMARY KEY,
                    spec            TEXT NOT NULL,
                    artikel_url     TEXT,
                    doi             TEXT,
                    pdf_url         TEXT,
                    titel           TEXT,
                    forfattare      TEXT[],
                    amnesord        TEXT[],
                    abstrakt        TEXT,
                    publicerad      DATE,
                    tidskrift_namn  TEXT,
                    volym_nummer    TEXT,
                    issn            TEXT,
                    sprak           TEXT,
                    licens          TEXT,
                    datestamp       TIMESTAMPTZ,
                    fulltext        TEXT,
                    fulltext_format TEXT,
                    fulltext_cachad TIMESTAMPTZ,
                    indexerad       TIMESTAMPTZ DEFAULT NOW()
                )
            """)
            cur.execute("""
                CREATE INDEX IF NOT EXISTS artikel_spec_idx
                    ON publicera_kb.artikel (spec)
            """)
            cur.execute("""
                CREATE INDEX IF NOT EXISTS artikel_sprak_idx
                    ON publicera_kb.artikel (sprak)
            """)
            cur.execute("""
                CREATE INDEX IF NOT EXISTS artikel_publicerad_idx
                    ON publicera_kb.artikel (publicerad DESC NULLS LAST)
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS publicera_kb.sync_status (
                    spec          TEXT PRIMARY KEY,
                    senast_synkad TIMESTAMPTZ,
                    antal_poster  INTEGER DEFAULT 0,
                    status        TEXT DEFAULT 'klar'
                )
            """)
        else:
            # SQLite — enklare schema utan prefix, TEXT för arrayer och tidsstämplar
            cur.execute("""
                CREATE TABLE IF NOT EXISTS tidskrift (
                    spec          TEXT PRIMARY KEY,
                    namn          TEXT NOT NULL,
                    ddk_avdelning TEXT,
                    ddk_kod       TEXT,
                    sao_amnesord  TEXT,
                    antal_poster  INTEGER,
                    synkad        INTEGER DEFAULT 0,
                    uppdaterad    TEXT DEFAULT (datetime('now'))
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS artikel (
                    oai_id          TEXT PRIMARY KEY,
                    spec            TEXT NOT NULL,
                    artikel_url     TEXT,
                    doi             TEXT,
                    pdf_url         TEXT,
                    titel           TEXT,
                    forfattare      TEXT,
                    amnesord        TEXT,
                    abstrakt        TEXT,
                    publicerad      TEXT,
                    tidskrift_namn  TEXT,
                    volym_nummer    TEXT,
                    issn            TEXT,
                    sprak           TEXT,
                    licens          TEXT,
                    datestamp       TEXT,
                    fulltext        TEXT,
                    fulltext_format TEXT,
                    fulltext_cachad TEXT,
                    indexerad       TEXT DEFAULT (datetime('now'))
                )
            """)
            cur.execute("""
                CREATE INDEX IF NOT EXISTS artikel_spec_idx ON artikel (spec)
            """)
            cur.execute("""
                CREATE INDEX IF NOT EXISTS artikel_publicerad_idx
                    ON artikel (publicerad DESC)
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS sync_status (
                    spec          TEXT PRIMARY KEY,
                    senast_synkad TEXT,
                    antal_poster  INTEGER DEFAULT 0,
                    status        TEXT DEFAULT 'klar'
                )
            """)
    conn.commit()

    # === Migrationer after publication ========================================
    # M1: Konvertera fts_tsv till generated column med 'simple' (v2.0.0, 2026-05-22)
    #     Blandspråkig korpus (sv + en) — 'simple' ger korrekt matchning utan stemming.
    #     Generated column underhålls automatiskt av PostgreSQL vid upsert;
    #     synk-skriptet behöver inte längre uppdatera fts_tsv manuellt.
    if _ar_postgres():
        with _cursor(conn) as cur:
            cur.execute("""
                DO $$
                BEGIN
                    IF NOT EXISTS (
                        SELECT 1 FROM information_schema.columns
                        WHERE table_schema = 'publicera_kb'
                          AND table_name   = 'artikel'
                          AND column_name  = 'fts_tsv'
                          AND is_generated = 'ALWAYS'
                    ) THEN
                        ALTER TABLE publicera_kb.artikel DROP COLUMN IF EXISTS fts_tsv;
                        ALTER TABLE publicera_kb.artikel
                            ADD COLUMN fts_tsv TSVECTOR
                            GENERATED ALWAYS AS (
                                to_tsvector('simple'::regconfig,
                                    coalesce(titel,'') || ' ' || coalesce(abstrakt,''))
                            ) STORED;
                    END IF;
                END$$
            """)
            cur.execute("""
                CREATE INDEX IF NOT EXISTS artikel_fts_idx
                    ON publicera_kb.artikel USING GIN (fts_tsv)
            """)
        conn.commit()


# ---------------------------------------------------------------------------
# OAI-PMH hjälpare
# ---------------------------------------------------------------------------


def _text(elem, tag: str, ns: str = NS_OAI) -> str:
    child = elem.find(f"{{{ns}}}{tag}")
    return child.text.strip() if child is not None and child.text else ""


def _falt(meta, tag: str) -> list[str]:
    return [e.text.strip() for e in meta.findall(f"{{{NS_DC}}}{tag}") if e.text]


def _tolka_post(record) -> dict | None:
    """
    Tolkar ett OAI-PMH record-element till en dict redo för spara_artikel().

    DC-format på Publicera:
    - dc:identifier  → artikel-URL ELLER DOI (två separata element)
    - dc:relation    → PDF-URL
    - dc:source      → tidskriftsnamn+volym/nummer ELLER ISSN (flera element)
    - dc:subject     → ämnesord (flera element)
    - dc:creator     → författare (flera element)
    - dc:date        → publiceringsdatum (YYYY-MM-DD eller YYYY)
    - dc:rights      → licens-URL (Creative Commons eller liknande)
    - dc:publisher   → tidskriftens namn
    - header/datestamp → OAI-PMH-tidsstämpel för posten
    """
    header = record.find(f"{{{NS_OAI}}}header")
    if header is None or header.get("status") == "deleted":
        return None

    oai_id    = _text(header, "identifier")
    datestamp = _text(header, "datestamp")
    set_specs = [
        s.text for s in header.findall(f"{{{NS_OAI}}}setSpec")
        if s.text and ":" not in s.text
    ]
    spec = set_specs[0] if set_specs else ""

    meta = record.find(f".//{{{NS_OAI_DC}}}dc")
    if meta is None:
        return None

    # dc:identifier — skilja artikel-URL från DOI
    identifiers = _falt(meta, "identifier")
    artikel_url = next(
        (u for u in identifiers if u.startswith("http") and "/article/view/" in u and u.count("/") > 5),
        next((u for u in identifiers if u.startswith("http")), None),
    )
    doi = next(
        (u for u in identifiers if u.startswith("10.") or "/doi/" in u or "doi.org" in u),
        None,
    )

    # dc:relation → PDF-URL
    relationer = _falt(meta, "relation")
    pdf_url = next(
        (r for r in relationer if r.startswith("http") and "/article/view/" in r),
        None,
    )

    # dc:source → ISSN (9 tecken, siffror+bindestreck) och volym/nummer (övriga)
    kallor = _falt(meta, "source")
    issn = next(
        (k for k in kallor if k.replace("-", "").isdigit() and len(k) == 9),
        None,
    )
    volym_nummer = next(
        (k for k in kallor if not k.replace("-", "").isdigit()),
        None,
    )

    # dc:date → publiceringsdatum
    datum_str = next(iter(_falt(meta, "date")), "")
    publicerad = None
    if datum_str:
        for fmt, lgt in (("%Y-%m-%d", 10), ("%Y-%m", 7), ("%Y", 4)):
            try:
                dt = datetime.strptime(datum_str[:lgt], fmt)
                publicerad = dt.date().isoformat()
                break
            except ValueError:
                continue

    # header/datestamp → timestamptz (None om ogiltigt format)
    ts = None
    if datestamp:
        try:
            ts = datetime.fromisoformat(datestamp.replace("Z", "+00:00"))
        except ValueError:
            pass

    # dc:rights → licens-URL (föredra Creative Commons-URL)
    rattigheter = _falt(meta, "rights")
    licens = next(
        (r for r in rattigheter if "creativecommons" in r or r.startswith("http")),
        next(iter(rattigheter), None),
    )

    beskrivningar = _falt(meta, "description")
    titlar        = _falt(meta, "title")

    return {
        "oai_id":         oai_id,
        "spec":           spec,
        "artikel_url":    artikel_url,
        "doi":            doi,
        "pdf_url":        pdf_url,
        "titel":          titlar[0] if titlar else None,
        "forfattare":     _falt(meta, "creator"),
        "amnesord":       _falt(meta, "subject"),
        "abstrakt":       beskrivningar[0] if beskrivningar else None,
        "publicerad":     publicerad,
        "tidskrift_namn": next(iter(_falt(meta, "publisher")), None),
        "volym_nummer":   volym_nummer,
        "issn":           issn,
        "sprak":          next(iter(_falt(meta, "language")), None),
        "licens":         licens,
        "datestamp":      ts,
    }


def hamta_artikel_fran_oai(spec: str, oai_id: str) -> dict | None:
    """
    Hämtar en post med OAI-PMH GetRecord.

    Returnerar None om Publicera svarar att posten inte finns. Kastar
    BotskyddFel om Anubis svarar i stället för OAI-servern, och
    PubliceraFel vid övriga fel.
    """
    # oai_id kommer från anroparen; kodas så att tecken som & och # inte
    # kan bryta upp eller förlänga frågesträngen.
    url = (
        f"{PUBLICERA_BASE}/{urllib.parse.quote(spec, safe='')}/oai"
        f"?verb=GetRecord&metadataPrefix=oai_dc"
        f"&identifier={urllib.parse.quote(oai_id, safe='')}"
    )
    innehall = _http_get(url)
    try:
        root = ET.fromstring(innehall)
    except ET.ParseError as fel:
        raise PubliceraFel(
            f"svaret för tidskriften '{spec}' är inte OAI-PMH-XML"
        ) from fel

    fel_elem = root.find(f".//{{{NS_OAI}}}error")
    if fel_elem is not None:
        kod = fel_elem.get("code", "")
        if kod == "idDoesNotExist":
            return None
        raise PubliceraFel(f"OAI-PMH-fel {kod}: {(fel_elem.text or '').strip()}")

    records = root.findall(f".//{{{NS_OAI}}}record")
    return _tolka_post(records[0]) if records else None


# ---------------------------------------------------------------------------
# HTTP och botskydd
# ---------------------------------------------------------------------------


class PubliceraFel(Exception):
    """Publicera kunde inte nås eller svarade med något oväntat."""


class BotskyddFel(Exception):
    """
    Publicera svarade med botskyddet Anubis i stället för det begärda innehållet.

    Anubis svarar med en HTML-sida (en JavaScript-utmaning eller en
    avvisning) där OAI-PMH-XML, en PDF eller en artikelsida väntades. Utan
    särskild hantering blir det ett parse-fel, en tom galley-lista eller,
    för HTML-galleys, en utmaningssida som cachas som artikelns fulltext.
    Undantaget skiljer botskyddet från vanliga hämtningsfel, så att
    verktyget kan säga vad som hänt.
    """

    def __init__(self, url: str):
        super().__init__(f"Anubis botskydd svarade för {url}")
        self.url = url


# Markörer som bara finns på Anubis egna sidor: de inbäddade JSON-blocken och
# sökvägen till dess statiska filer. Ordet "Anubis" ensamt räcker inte, det
# kan stå i en artikel om egyptisk religion.
_ANUBIS_MARKORER = (b"anubis_challenge", b"anubis_version", b"/.within.website/")


def _ar_anubis(innehall: bytes) -> bool:
    """Sant om innehållet är en HTML-sida från Anubis och inte källans eget svar."""
    borjan = innehall[:512].lstrip().lower()
    if not (borjan.startswith(b"<!doctype html") or borjan.startswith(b"<html")):
        return False
    return any(markor in innehall for markor in _ANUBIS_MARKORER)


def _http_get(url: str) -> bytes:
    """
    Hämtar url med projektets User-Agent.

    Kastar BotskyddFel när Anubis svarar i stället för källan, och
    PubliceraFel vid nätverks- och HTTP-fel.
    """
    req = urllib.request.Request(url, headers={"User-Agent": PUBLICERA_USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
            innehall = resp.read()
    except urllib.error.HTTPError as fel:
        # Anubis kan svara med en felkod; det är sidan i svaret som avgör
        # om det är botskyddet eller källan själv som sa nej.
        try:
            kropp = fel.read()
        except Exception:
            kropp = b""
        if _ar_anubis(kropp):
            raise BotskyddFel(url) from fel
        raise PubliceraFel(f"HTTP {fel.code} för {url}") from fel
    except (urllib.error.URLError, OSError) as fel:
        raise PubliceraFel(f"{url} svarar inte ({fel})") from fel
    if _ar_anubis(innehall):
        raise BotskyddFel(url)
    return innehall


# ---------------------------------------------------------------------------
# Galley-hämtning och format-konvertering
# ---------------------------------------------------------------------------


def _http_head_content_type(url: str) -> str | None:
    try:
        req = urllib.request.Request(
            url, method="HEAD", headers={"User-Agent": PUBLICERA_USER_AGENT}
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            ct = resp.headers.get("Content-Type", "")
            return ct.split(";")[0].strip() or None
    except Exception:
        return None


def hamta_galley_urls(landningssida_url: str) -> dict[str, str]:
    """
    Hämtar galley-URL:er från artikelns landningssida.
    OJS exponerar galleys som <a class="obj_galley_link ..."> i HTML:en.
    Returnerar {content_type: download_url}. Kastar PubliceraFel om sidan
    inte kan hämtas och BotskyddFel om Anubis svarar: en utmaningssida saknar
    galley-länkar och skulle annars se ut som en artikel utan fulltext.
    """
    content = _http_get(landningssida_url)

    html = content.decode("utf-8", errors="replace")

    # Primär: obj_galley_link-mönster
    hrefs = re.findall(
        r'class="obj_galley_link[^"]*"[^>]*href="([^"]+/article/view/[^"]+)"',
        html,
    )
    # Fallback: citation_pdf_url i meta-taggar
    if not hrefs:
        hrefs = re.findall(r'citation_pdf_url[^"]*content="([^"]+)"', html)

    galleys: dict[str, str] = {}
    for href in hrefs:
        download_url = href.replace("/article/view/", "/article/download/")
        ct = _http_head_content_type(download_url)
        if ct and ct not in galleys:
            galleys[ct] = download_url
        time.sleep(0.2)

    return galleys


def valj_basta_format(galleys: dict[str, str]) -> tuple[str, str] | None:
    """Väljer bästa format enligt prioriteringsordningen."""
    for fmt in FORMAT_PRIORITET:
        if fmt in galleys:
            return fmt, galleys[fmt]
    return None


def extrahera_text(content: bytes, content_type: str) -> str:
    """Konverterar nedladdat innehåll till ren klartext."""

    if content_type in ("application/xml", "text/xml"):
        try:
            root = ET.fromstring(content)
            delar = []
            for elem in root.iter():
                if elem.text and elem.text.strip():
                    delar.append(elem.text.strip())
                if elem.tail and elem.tail.strip():
                    delar.append(elem.tail.strip())
            return " ".join(delar)
        except Exception:
            return content.decode("utf-8", errors="replace")

    if content_type == "text/html":
        from html.parser import HTMLParser

        class _TextExtractor(HTMLParser):
            def __init__(self):
                super().__init__()
                self.delar: list[str] = []
                self._hoppa = False

            def handle_starttag(self, tag, attrs):
                if tag in ("script", "style", "nav", "header", "footer"):
                    self._hoppa = True

            def handle_endtag(self, tag):
                if tag in ("script", "style", "nav", "header", "footer"):
                    self._hoppa = False

            def handle_data(self, data):
                if not self._hoppa and data.strip():
                    self.delar.append(data.strip())

        parser = _TextExtractor()
        parser.feed(content.decode("utf-8", errors="replace"))
        return " ".join(parser.delar)

    if content_type == "application/epub+zip":
        try:
            delar = []
            with zipfile.ZipFile(BytesIO(content)) as zf:
                for name in sorted(zf.namelist()):
                    if name.endswith((".html", ".xhtml", ".htm")):
                        raw = zf.read(name).decode("utf-8", errors="replace")
                        text = re.sub(r"<[^>]+>", " ", raw)
                        text = re.sub(r"\s+", " ", text).strip()
                        if text:
                            delar.append(text)
            return " ".join(delar)
        except Exception:
            return ""

    if content_type == "application/pdf":
        try:
            import pdfplumber
            delar = []
            with pdfplumber.open(BytesIO(content)) as pdf:
                for page in pdf.pages:
                    t = page.extract_text()
                    if t:
                        delar.append(t)
            return " ".join(delar)
        except Exception:
            return ""

    return content.decode("utf-8", errors="replace")


class FulltextSaknas(Exception):
    """Fulltexten kunde inte hämtas; meddelandet anger orsaken."""


def hamta_fulltext(artikel: dict) -> tuple[str, str]:
    """
    Hämtar, konverterar och returnerar (text, content_type) för en artikel.
    Väljer bästa tillgängliga format automatiskt.

    Kastar FulltextSaknas med orsaken när ingen text kan hämtas, så att
    verktyget kan säga varför i stället för bara att det misslyckades.
    BotskyddFel släpps igenom.
    """
    url = artikel.get("artikel_url")
    if not url:
        raise FulltextSaknas("artikeln saknar länk till en artikelsida hos Publicera")
    try:
        galleys = hamta_galley_urls(url)
    except PubliceraFel as fel:
        raise FulltextSaknas(f"artikelsidan kunde inte hämtas: {fel}") from fel
    if not galleys:
        raise FulltextSaknas(f"artikelsidan {url} länkar inte till någon nedladdningsbar fulltext")
    valt = valj_basta_format(galleys)
    if not valt:
        raise FulltextSaknas(
            "fulltexten finns bara i format som inte kan textextraheras: "
            + ", ".join(sorted(galleys))
        )
    content_type, download_url = valt
    try:
        content = _http_get(download_url)
    except PubliceraFel as fel:
        raise FulltextSaknas(f"fulltexten ({content_type}) kunde inte hämtas: {fel}") from fel
    text = extrahera_text(content, content_type)
    if not text.strip():
        raise FulltextSaknas(
            f"textextraktionen ur {content_type} gav ingen text "
            "(t.ex. en skannad PDF utan textlager)"
        )
    return text, content_type


# ---------------------------------------------------------------------------
# Cache-hjälpare
# ---------------------------------------------------------------------------


def spara_artikel(conn, artikel: dict) -> None:
    forfattare = _till_db_lista(artikel.get("forfattare") or [])
    amnesord   = _till_db_lista(artikel.get("amnesord") or [])
    if _ar_postgres():
        with _cursor(conn) as cur:
            cur.execute("""
                INSERT INTO publicera_kb.artikel
                    (oai_id, spec, artikel_url, doi, pdf_url,
                     titel, forfattare, amnesord, abstrakt,
                     publicerad, tidskrift_namn, volym_nummer, issn,
                     sprak, licens, datestamp, indexerad)
                VALUES
                    (%(oai_id)s, %(spec)s, %(artikel_url)s, %(doi)s, %(pdf_url)s,
                     %(titel)s, %(forfattare)s, %(amnesord)s, %(abstrakt)s,
                     %(publicerad)s, %(tidskrift_namn)s, %(volym_nummer)s, %(issn)s,
                     %(sprak)s, %(licens)s, %(datestamp)s, NOW())
                ON CONFLICT (oai_id) DO UPDATE SET
                    artikel_url    = EXCLUDED.artikel_url,
                    doi            = EXCLUDED.doi,
                    pdf_url        = EXCLUDED.pdf_url,
                    titel          = EXCLUDED.titel,
                    forfattare     = EXCLUDED.forfattare,
                    amnesord       = EXCLUDED.amnesord,
                    abstrakt       = EXCLUDED.abstrakt,
                    publicerad     = EXCLUDED.publicerad,
                    tidskrift_namn = EXCLUDED.tidskrift_namn,
                    volym_nummer   = EXCLUDED.volym_nummer,
                    issn           = EXCLUDED.issn,
                    sprak          = EXCLUDED.sprak,
                    licens         = EXCLUDED.licens,
                    datestamp      = EXCLUDED.datestamp,
                    indexerad      = NOW()
                -- fts_tsv är en generated column — uppdateras automatiskt av PostgreSQL
            """, {**artikel, "forfattare": forfattare, "amnesord": amnesord})
    else:
        with _cursor(conn) as cur:
            cur.execute("""
                INSERT INTO artikel
                    (oai_id, spec, artikel_url, doi, pdf_url,
                     titel, forfattare, amnesord, abstrakt,
                     publicerad, tidskrift_namn, volym_nummer, issn,
                     sprak, licens, datestamp, indexerad)
                VALUES
                    (:oai_id, :spec, :artikel_url, :doi, :pdf_url,
                     :titel, :forfattare, :amnesord, :abstrakt,
                     :publicerad, :tidskrift_namn, :volym_nummer, :issn,
                     :sprak, :licens, :datestamp, datetime('now'))
                ON CONFLICT (oai_id) DO UPDATE SET
                    artikel_url    = excluded.artikel_url,
                    doi            = excluded.doi,
                    pdf_url        = excluded.pdf_url,
                    titel          = excluded.titel,
                    forfattare     = excluded.forfattare,
                    amnesord       = excluded.amnesord,
                    abstrakt       = excluded.abstrakt,
                    publicerad     = excluded.publicerad,
                    tidskrift_namn = excluded.tidskrift_namn,
                    volym_nummer   = excluded.volym_nummer,
                    issn           = excluded.issn,
                    sprak          = excluded.sprak,
                    licens         = excluded.licens,
                    datestamp      = excluded.datestamp,
                    indexerad      = datetime('now')
            """, {**artikel, "forfattare": forfattare, "amnesord": amnesord})
    conn.commit()


def spara_fulltext(conn, oai_id: str, text: str, content_type: str) -> None:
    tabell = _prefix("artikel")
    if _ar_postgres():
        with _cursor(conn) as cur:
            cur.execute(
                f"UPDATE {tabell} SET fulltext=%s, fulltext_format=%s,"
                " fulltext_cachad=NOW() WHERE oai_id=%s",
                (text, content_type, oai_id),
            )
    else:
        with _cursor(conn) as cur:
            cur.execute(
                f"UPDATE {tabell} SET fulltext=?, fulltext_format=?,"
                " fulltext_cachad=datetime('now') WHERE oai_id=?",
                (text, content_type, oai_id),
            )
    conn.commit()


def hamta_cachad_artikel(conn, oai_id: str) -> dict | None:
    tabell = _prefix("artikel")
    ph = "%s" if _ar_postgres() else "?"
    with _cursor(conn) as cur:
        cur.execute(f"SELECT * FROM {tabell} WHERE oai_id = {ph}", (oai_id,))
        row = cur.fetchone()
    return _normalisera_rad(row)


# ---------------------------------------------------------------------------
# MCP-server
# ---------------------------------------------------------------------------

mcp = MCPServer(
    "publicera-kb",
    instructions=(
        "MCP-server för öppet tillgängliga svenska vetenskapliga tidskrifter på "
        "KB Publicera (publicera.kb.se). Verktygen har prefixet publicera_. "
        "ARBETSORDNING: publicera_lista_tidskrifter ger tidskrifternas spec-kod och "
        "DDK-avdelning. publicera_sok söker i titlar och abstrakt i den lokala cachen "
        "och returnerar oai_id och spec för varje träff. publicera_hamta_artikel tar "
        "oai_id och spec därifrån och hämtar fulltexten från Publicera. "
        "SÖKTERMER: kommatecken skiljer OR-grenar, orden inom en gren matchas med AND. "
        "Tidskrifterna publicerar på flera språk, så sök med termerna på flera språk, "
        "t.ex. 'rättssäkerhet, legal certainty'. "
        "TÄCKNING: sökningen omfattar bara det som synkats till cachen, och "
        "DDK-filtret i konfigurationen kan utesluta hela ämnesområden; "
        "publicera_lista_tidskrifter visar vilka tidskrifter som finns. "
        "CITAT: fulltexten kapas vid max_tecken (standard 8 000). Ett kapat svar "
        "anger anropet för att läsa vidare med fran_tecken. Citera aldrig ordagrant "
        "ur ett kapat utdrag utan att ha läst hela passagen."
    ),
    version="3.0.1",
    cache_hints=CACHE_HINTAR,
)


# ---------------------------------------------------------------------------
# Returtyper
# ---------------------------------------------------------------------------

# Abstrakten i sökträffar kortas så att 50 träffar håller svaret litet.
# Hela abstraktet finns i publicera_hamta_artikel.
_ABSTRAKT_MAX_TECKEN = 300


class Tidskrift(TypedDict):
    spec: str
    namn: str
    ddk_avdelning: str | None
    ddk_kod: str | None
    antal_cachade: int


class Tidskriftslista(TypedDict):
    antal: int
    ddk_filter: list[str]
    tidskrifter: list[Tidskrift]


class Soktraff(TypedDict):
    oai_id: str
    spec: str
    titel: str | None
    forfattare: list[str]
    publicerad: str | None
    ddk_avdelning: str | None
    doi: str | None
    artikel_url: str | None
    abstrakt: str | None
    abstrakt_kapat: bool


class Sokresultat(TypedDict):
    sokterm: str
    sokta_termer: list[str]
    ddk_filter: list[str]
    antal: int
    fler_kan_finnas: bool
    traffar: list[Soktraff]


# ---------------------------------------------------------------------------
# Verktyg
# ---------------------------------------------------------------------------

# publicera_lista_tidskrifter och publicera_sok returnerar typade svar: de
# levererar identifierare (spec, oai_id, ddk_avdelning) som nästa anrop tar
# som indata, och det kedjar säkrast som fält. publicera_hamta_artikel
# returnerar markdown, eftersom artikeltexten i sig är produkten.


@mcp.tool(title="Lista tidskrifter på KB Publicera", annotations=LASNING_DB)
def publicera_lista_tidskrifter(
    ddk_filter: Annotated[str, Field(description=(
        "Filtrera på DDK-avdelning, t.ex. '340' för juridik. "
        "Lämna tomt för alla konfigurerade avdelningar."
    ))] = "",
) -> Tidskriftslista:
    """Listar alla indexerade tidskrifter på KB Publicera med DDK-avdelning och antal cachade artiklar. Använd för att ge en källöversikt eller för att hitta rätt tidskriftskod (spec) inför en artikelsökning."""
    ddk = ddk_filter.strip()
    aktiv_ddk = [ddk] if ddk else list(DDK_FILTER)
    t_tab = _prefix("tidskrift")
    a_tab = _prefix("artikel")

    params: list = []
    where_sql = ""
    if aktiv_ddk:
        if _ar_postgres():
            where_sql = "WHERE t.ddk_avdelning = ANY(%s)"
            params.append(aktiv_ddk)
        else:
            where_sql = f"WHERE t.ddk_avdelning IN ({','.join('?' * len(aktiv_ddk))})"
            params.extend(aktiv_ddk)
    nulls = "NULLS LAST" if _ar_postgres() else ""

    with _anslutning() as conn, _cursor(conn) as cur:
        cur.execute(f"""
            SELECT t.spec, t.namn, t.ddk_avdelning, t.ddk_kod,
                   COUNT(a.oai_id) AS antal_cachade
            FROM {t_tab} t
            LEFT JOIN {a_tab} a ON a.spec = t.spec
            {where_sql}
            GROUP BY t.spec, t.namn, t.ddk_avdelning, t.ddk_kod
            ORDER BY t.ddk_avdelning {nulls}, t.namn
        """, params)
        rows = cur.fetchall()

    tidskrifter: list[Tidskrift] = [
        {
            "spec": r["spec"],
            "namn": r["namn"],
            "ddk_avdelning": r["ddk_avdelning"],
            "ddk_kod": r["ddk_kod"],
            "antal_cachade": int(r["antal_cachade"] or 0),
        }
        for r in rows
    ]
    return {"antal": len(tidskrifter), "ddk_filter": aktiv_ddk, "tidskrifter": tidskrifter}


@mcp.tool(title="Sök artiklar på KB Publicera", annotations=LASNING_DB)
def publicera_sok(
    sokterm: Annotated[str, Field(description=(
        "Sökterm eller kommaseparerad lista av termer. "
        "Varje kommaavdelad term matchas med OR-logik — "
        "t.ex. 'rättssäkerhet, legal certainty, Rechtssicherheit' "
        "hittar artiklar som innehåller någon av termerna. "
        "Ord inom en term matchas med AND."
    ))],
    ddk_avdelning: Annotated[str, Field(description=(
        "Begränsa till en eller flera DDK-avdelningar, "
        "kommaseparerade, t.ex. '340,350' eller '900'. "
        "Lämna tomt för att söka i alla avdelningar."
    ))] = "",
    max_resultat: Annotated[int, Field(
        description="Maximalt antal resultat (standard: 10, max: 50).",
    )] = 10,
) -> Sokresultat:
    """Sökning i titlar och abstrakt för artiklar på KB Publicera. Söker i all cachad data. Returnerar träffar med titel, författare, år, tidskrift och abstrakt."""
    sokterm = sokterm.strip()
    # Kommatecken är det enda som delar söktermen i OR-grenar. Ord inom en
    # gren matchas med AND. Att dela på mellanslag vore att bryta upp fraser
    # ("legal certainty" -> "legal" OR "certainty"), vilket ger alldeles för
    # breda träffar i en stor korpus.
    sokterm_delar = [t.strip() for t in sokterm.split(",") if t.strip()]
    if not sokterm_delar:
        raise ToolError("Ange en sökterm.")
    ddk_avdelning_lista = [k.strip() for k in ddk_avdelning.split(",") if k.strip()]
    max_resultat = max(1, min(int(max_resultat), 50))

    a_tab = _prefix("artikel")
    t_tab = _prefix("tidskrift")
    aktiv_ddk = ddk_avdelning_lista or list(DDK_FILTER)
    alla_termer = sokterm_delar + expandera_fraga(sokterm)

    with _anslutning() as conn, _cursor(conn) as cur:
        if _ar_postgres():
            ddk_sql = ""
            ddk_params: list = []
            if aktiv_ddk:
                ddk_sql = f"AND t.ddk_avdelning IN ({','.join(['%s'] * len(aktiv_ddk))})"
                ddk_params = list(aktiv_ddk)

            # fts_tsv är en generated column med 'simple'-konfiguration:
            # korpusen blandar svenska och engelska, så stemming för ett
            # av språken skulle ge fel matchningar i det andra.
            fts_or_delar = " || ".join(["plainto_tsquery('simple', %s)"] * len(alla_termer))
            cur.execute(f"""
                SELECT a.oai_id, a.spec, a.titel, a.forfattare, a.publicerad,
                       a.abstrakt, a.doi, a.artikel_url, t.ddk_avdelning,
                       ts_rank(a.fts_tsv, {fts_or_delar}) AS rank
                FROM {a_tab} a
                JOIN {t_tab} t ON t.spec = a.spec
                WHERE a.fts_tsv @@ ({fts_or_delar})
                {ddk_sql}
                ORDER BY rank DESC
                LIMIT %s
            """, alla_termer + alla_termer + ddk_params + [max_resultat])
        else:
            # SQLite-schemat har inget fulltextindex; LIKE med OR över
            # termerna ger samma OR-semantik, men utan rangordning.
            like_delar = " OR ".join(
                ["(lower(a.titel) LIKE lower(?) OR lower(a.abstrakt) LIKE lower(?))"]
                * len(alla_termer)
            )
            params_sq: list = []
            for t in alla_termer:
                params_sq.extend([f"%{t}%", f"%{t}%"])
            ddk_sql = ""
            if aktiv_ddk:
                ddk_sql = f"AND t.ddk_avdelning IN ({','.join('?' * len(aktiv_ddk))})"
                params_sq.extend(aktiv_ddk)
            params_sq.append(max_resultat)
            cur.execute(f"""
                SELECT a.oai_id, a.spec, a.titel, a.forfattare, a.publicerad,
                       a.abstrakt, a.doi, a.artikel_url, t.ddk_avdelning
                FROM {a_tab} a
                JOIN {t_tab} t ON t.spec = a.spec
                WHERE ({like_delar})
                {ddk_sql}
                ORDER BY a.publicerad DESC
                LIMIT ?
            """, params_sq)
        rows = cur.fetchall()

    traffar: list[Soktraff] = []
    for rad in rows:
        r = _normalisera_rad(rad)
        abstrakt = r["abstrakt"]
        kapat = bool(abstrakt) and len(abstrakt) > _ABSTRAKT_MAX_TECKEN
        traffar.append({
            "oai_id": r["oai_id"],
            "spec": r["spec"],
            "titel": r["titel"],
            "forfattare": list(r["forfattare"] or []),
            # Postgres ger date, SQLite en ISO-sträng.
            "publicerad": str(r["publicerad"]) if r["publicerad"] else None,
            "ddk_avdelning": r["ddk_avdelning"],
            "doi": r["doi"],
            "artikel_url": r["artikel_url"],
            "abstrakt": abstrakt[:_ABSTRAKT_MAX_TECKEN] + "…" if kapat else abstrakt,
            "abstrakt_kapat": kapat,
        })

    return {
        "sokterm": sokterm,
        "sokta_termer": alla_termer,
        "ddk_filter": aktiv_ddk,
        "antal": len(traffar),
        # LIMIT gör att det verkliga antalet träffar är okänt när taket nås.
        "fler_kan_finnas": len(traffar) >= max_resultat,
        "traffar": traffar,
    }


@mcp.tool(
    title="Hämta artikel från KB Publicera",
    annotations=LASNING_EXTERN,
    structured_output=False,
)
def publicera_hamta_artikel(
    oai_id: Annotated[str, Field(description=(
        "Artikelns OAI-identifierare, "
        "t.ex. 'oai:ojs.publicera.kb.se:article/17638'."
    ))],
    spec: Annotated[str, Field(description=(
        "Tidskriftens spec-kod, t.ex. 'ejels' eller 'sjpa'. "
        "Krävs om artikeln inte finns i cachen."
    ))] = "",
    max_tecken: Annotated[int, Field(description=(
        "Teckentak för fulltexten (standard 8 000, 0 = hela artikeln). "
        "Höj taket eller använd fran_tecken för att läsa vidare i "
        "längre artiklar."
    ))] = 8000,
    fran_tecken: Annotated[int, Field(
        description="Börja fulltexten vid denna teckenposition — för att läsa vidare.",
    )] = 0,
) -> str:
    """Hämtar fullständig metadata och fulltext för en specifik artikel. Laddar ned och konverterar från bästa tillgängliga format i prioritetsordning: XML > HTML > EPUB > PDF. Resultatet cachelagras i den lokala databasen. Kräver oai_id; ange även spec om artikeln inte redan finns i cachen."""
    oai_id = oai_id.strip()
    spec = spec.strip()
    max_tecken = max(0, int(max_tecken or 0))
    fran_tecken = max(0, int(fran_tecken or 0))

    if not oai_id:
        raise ToolError("Ange ett oai_id.")

    try:
        with _anslutning() as conn:
            artikel = hamta_cachad_artikel(conn, oai_id)

            if not artikel:
                if not spec:
                    raise ToolError(
                        f"Artikeln {oai_id} finns inte i cachen. Ange spec "
                        "(tidskriftskoden, t.ex. 'ejels') för att hämta den från "
                        "Publicera. Koden finns i publicera_sok och "
                        "publicera_lista_tidskrifter."
                    )
                try:
                    ny = hamta_artikel_fran_oai(spec, oai_id)
                except PubliceraFel as fel:
                    raise ToolError(
                        f"Kunde inte hämta {oai_id} från Publicera: {fel}. "
                        f"Kontrollera att '{spec}' är tidskriftens spec-kod, "
                        "eller försök igen om en stund."
                    ) from fel
                if not ny:
                    raise ToolError(
                        f"Artikeln {oai_id} finns inte i tidskriften '{spec}' "
                        "enligt Publicera. Kontrollera att oai_id och spec hör ihop."
                    )
                if not ny.get("spec"):
                    ny["spec"] = spec
                spara_artikel(conn, ny)
                artikel = hamta_cachad_artikel(conn, oai_id) or ny

            fulltext = artikel.get("fulltext")
            fulltext_format = artikel.get("fulltext_format")
            fulltext_orsak = ""
            if not fulltext:
                # Metadata och abstrakt är användbara även utan fulltext, så
                # det blir ett svar med orsaken i stället för ett verktygsfel.
                try:
                    fulltext, fulltext_format = hamta_fulltext(artikel)
                    spara_fulltext(conn, oai_id, fulltext, fulltext_format)
                except FulltextSaknas as fel:
                    log.warning("Fulltext saknas för %s: %s", oai_id, fel)
                    fulltext_orsak = str(fel)
    except BotskyddFel as fel:
        log.warning("%s", fel)
        raise ToolError(
            "Publicera (publicera.kb.se) svarade med sitt botskydd Anubis i "
            f"stället för det begärda innehållet ({fel.url}). Servern "
            "identifierar sig med en egen User-Agent som Anubis normalt "
            "släpper igenom, så skyddet har troligen skärpts eller sajten är "
            "hårt belastad. Inget har cachats från svaret. Försök igen om en "
            "stund, eller läs artikeln i en webbläsare."
        ) from fel

    if fulltext and fran_tecken and fran_tecken >= len(fulltext):
        raise ToolError(
            f"fran_tecken={fran_tecken} ligger bortom fulltextens slut "
            f"({len(fulltext):,} tecken)."
        )

    forfattare = ", ".join(artikel.get("forfattare") or []) or "Okänd"
    ar = str(artikel.get("publicerad") or "")[:4] or "?"

    delar = [
        f"## {artikel.get('titel') or 'Utan titel'}",
        f"**Författare:** {forfattare}",
        f"**År:** {ar} | **Tidskrift:** `{artikel.get('spec') or '–'}`",
    ]
    if artikel.get("doi"):
        delar.append(f"**DOI:** {artikel['doi']}")
    if artikel.get("artikel_url"):
        delar.append(f"**URL:** {artikel['artikel_url']}")
    if fulltext_format:
        delar.append(f"**Hämtat som:** {fulltext_format}")
    if artikel.get("amnesord"):
        delar.append(f"**Ämnesord:** {', '.join(artikel['amnesord'])}")
    if artikel.get("abstrakt"):
        delar.append(f"\n### Abstrakt\n{artikel['abstrakt']}")

    if fulltext:
        # Ett kapat svar anger alltid intervallet och det färdiga anropet
        # för att läsa vidare, så att resten av artikeln går att nå.
        if max_tecken and len(fulltext) > fran_tecken + max_tecken:
            visning = fulltext[fran_tecken:fran_tecken + max_tecken]
            brytpunkt = max(visning.rfind(" "), visning.rfind("\n"))
            if brytpunkt > max_tecken * 0.6:
                visning = visning[:brytpunkt]
            visning = visning.rstrip()
            nasta = fran_tecken + len(visning)
            visning += (
                f"\n\n*[Visar tecken {fran_tecken + 1:,}–{nasta:,} av {len(fulltext):,}. "
                f"Läs vidare: publicera_hamta_artikel(oai_id=\"{oai_id}\", "
                f"fran_tecken={nasta})]*"
            )
        else:
            visning = fulltext[fran_tecken:]
        delar.append(f"\n### Fulltext\n{visning}")
    else:
        delar.append(f"\n*Fulltext kunde inte hämtas: {fulltext_orsak}.*")

    return "\n\n".join(delar)


# ---------------------------------------------------------------------------
# Start
# ---------------------------------------------------------------------------


def initiera_schema() -> None:
    """Skapar och migrerar schemat. Körs vid uppstart i båda transportlägena."""
    conn = _hamta_db()
    try:
        ensure_schema(conn)
    finally:
        conn.close()


if __name__ == "__main__":
    # starta() fångar ett misslyckat initiera_schema(), så att servern står
    # kvar i MCP-klienten även när databasen är nere vid uppstart.
    starta(mcp, standardport=8012, initiera=initiera_schema)
