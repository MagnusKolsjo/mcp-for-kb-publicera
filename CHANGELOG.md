# Ändringslogg

Alla märkbara ändringar i detta projekt dokumenteras här.
Formatet följer [Keep a Changelog](https://keepachangelog.com/sv/1.0.0/).

---

## [Unreleased]

## [3.0.1] — 2026-12-21

### Fixat

- `--installera-schema` väljer Python-tolken i ordningen `PYTHON_SOKVAG`, `.venv` i
  skriptmappen, `.venv` i mappen ovanför, och följer inte längre symlänkar i sökvägen. En
  venv som är en symlänk kan då bytas utan att jobbet installeras om. `config.example.env`
  sätter inte längre `PYTHON_SOKVAG`.

## [3.0.0] — 2026-09-26

### Ändrat

- Frågeexpansion på serversidan har inget förvalt modellnamn. `QUERY_EXPANSION_MODEL` anges alltid i `.env` (platshållare `<modellnamn>` i `config.example.env`).
- Texterna är produktneutrala: README, konfigurationsexempel, kommentarer och äldre CHANGELOG-poster nämner MCP-klienten i stället för en viss klient. Konfigurationsexemplet heter nu `mcp_klient_konfiguration.json` (tidigare `claude_desktop_config_snippet.json`).
- User-Agent-strängen följer huvudversionen: `mcp-for-kb-publicera/3.0`.
- **Brytande: kräver `mcp` 2.x** (`mcp>=2.0,<3`). Servern bygger på `MCPServer`
  i stället för lågnivå-`Server`. Verktygsnamn, parametrar och beskrivningar
  är oförändrade.
- **Brytande: `publicera_lista_tidskrifter` och `publicera_sok` returnerar
  strukturerade svar** (`structuredContent` med utdataschema) i stället för
  markdown. Sökträffarna bär `oai_id` och `spec` som fält för kedjning till
  `publicera_hamta_artikel`, `fler_kan_finnas` när taket `max_resultat` nås
  och `abstrakt_kapat` när abstraktet kortats. `publicera_hamta_artikel`
  returnerar fortfarande markdown.
- **Brytande: förväntade fel är verktygsfel.** Tom sökterm, okänt `oai_id`
  utan `spec`, en artikel som inte finns hos Publicera, en databas som inte
  svarar och botskyddet returneras med `isError` och ett förklarande
  meddelande, i stället för som vanlig text.
- Verktygen är synkrona och körs på arbetstrådar. Tidigare körde de
  blockerande nätverks- och databasanrop direkt i händelseloopen.

### Tillagt

- **http-transport** (Streamable HTTP) via `MCP_TRANSPORT=http`, standardport
  8012. **Brytande för den som sätter upp http:** läget kräver `MCP_API_KEY`
  och startar inte utan nyckel.
- Titel och annotationer på alla verktyg, serverinstruktioner,
  versionsnummer och cachningshintar för verktygslistan.
- **Igenkänning av botskyddet Anubis.** En utmaningssida där OAI-PMH-XML,
  artikelsida eller fulltext väntades ger ett verktygsfel som säger att
  botskyddet stoppade anropet.

### Rättat

- En Anubis-utmaning på en HTML-galley kunde cachas som artikelns fulltext,
  och en utmaning på landningssidan såg ut som en artikel utan fulltext.
- OAI-PMH GetRecord skickade urllibs standard-User-Agent i stället för
  projektets egen.
- OAI-PMH GetRecord skiljer nu på en post som inte finns (`idDoesNotExist`),
  HTTP-fel och svar som inte är XML; tidigare gav alla samma meddelande.
- **Synken flyttade fram checkpointen även när hämtningen felat.** När en sida
  i `02_synka_metadata.py` inte kunde hämtas avbröts tidskriften, men
  `senast_synkad` sattes ändå till nu, så poster från perioden med fel kom
  aldrig med i senare inkrementella körningar. Checkpointen flyttas nu bara
  fram när hela perioden hämtats utan fel, och sätts till synkens starttid;
  vid fel markeras tidskriften med `status = 'fel'` och skriptet avslutar med
  kod 1. Den som kört inkrementella synkar under perioder med fel bör köra
  `02_synka_metadata.py --force` en gång.
- Synkskripten (`01_inventera_tidskrifter.py`, `02_synka_metadata.py`) skickar
  projektets User-Agent och känner igen Anubis. En utmaningssida avbryter
  körningen i stället för att tolkas som ett parse-fel, och inventeringen
  skriver inte över `tidskrifter.json` eller databasen med en ofullständig lista.
- När fulltexten inte kunde hämtas sa `publicera_hamta_artikel` bara att den
  saknades. Svaret anger nu orsaken: artikelsidan eller fulltexten svarade
  inte (med HTTP-status eller nätverksfel), sidan länkar inte till någon
  fulltext, formatet kan inte textextraheras eller extraktionen gav ingen text.
- `oai_id` och `spec` URL-kodas i OAI-PMH GetRecord, så att tecken som `&`
  och `#` inte kan förändra frågan.
- `max_resultat` under 1 gav en ogiltig `LIMIT`; värdet begränsas nu till 1–50.
- `fran_tecken` bortom fulltextens slut gav en tom fulltext utan förklaring.

---

## [2.1.0] — 2026-08-10

### Tillagt

- **`max_tecken` och `fran_tecken` i `publicera_hamta_artikel`** (standard 8 000
  tecken, `0` ger hela artikeln).

### Ändrat

- **Trunkeringen visar nu vägen vidare.** Fulltexten kapades tidigare vid 8 000 tecken
  med markeringen `[Trunkerad — N tecken totalt]`. Markeringen var korrekt men det fanns
  inget sätt att läsa resten — artikeln bortom teckengränsen var oåtkomlig. Markeringen
  anger nu vilket intervall som visas och det färdiga anropet för att fortsätta:
  `[Visar tecken 8 001–16 000 av 82 892. Läs vidare: publicera_hamta_artikel(oai_id="…", fran_tecken=16000)]`.
  Kapningen sker dessutom på ordgräns i stället för mitt i ett ord.

### Bakgrund

Genomför projektets svarskontrakt (`00-las-forst.md` → "Svarskontraktet — storlek,
trunkering, adressering och sökning"). Additiva parametrar och fält; inga brytande
ändringar och inga schemaändringar. Cachen och databasen lagrar fortfarande hela
texten — trunkeringen gäller bara svaret till anroparen, så sökning och indexering
påverkas inte.

---

## [2.0.1] — 2026-05-22

### Åtgärdat

- **Migration M1** — `array_to_string(amnesord, ' ')` orsakade `generation expression is not immutable`
  eftersom `array_to_string(anyarray, text)` är STABLE (ej IMMUTABLE) i PostgreSQL.
  Lösning: `amnesord` utesluts ur generated column-uttrycket; FTS indexerar `titel || abstrakt`.
  `'simple'::regconfig`-casten behålls (krävs för att `to_tsvector` ska godkännas som immutable).

---

---

## [2.0.0] — 2026-05-22

Första publika version. Samlar alla ändringar sedan intern prototyp.

### Bakåtbrytande ändringar

- **Servernamn ändrat** — MCP-servernamnet är nu `publicera-kb` (tidigare `publicera-kb-v4`).
  Uppdatera `mcpServers`-nyckeln i MCP-klientens konfiguration och starta om klienten.
- **`publicera_lista_tidskrifter`** — parametern heter nu `ddk_filter` (tidigare `ddc_filter`).
  Anrop med `ddc_filter` ignoreras tyst; använd `ddk_filter`.
- **`fts_tsv`** är nu en `GENERATED ALWAYS AS`-kolumn. Schemamigrationen (M1) körs automatiskt
  vid uppstart. En full omsynk krävs för att backfilla `publicerad`-fält (se nedan).

### Tillagt

- FTS-kolumn `fts_tsv` som generated column med `'simple'::regconfig` — passar blandspråkig
  korpus (svenska + engelska) utan stemming. Indexerar `titel || abstrakt`; `amnesord` (TEXT[])
  utesluts eftersom `array_to_string()` är STABLE (ej IMMUTABLE) och inte tillåts i generated columns.
  PostgreSQL underhåller kolumnen automatiskt vid upsert.
- GIN-index `artikel_fts_idx` på `fts_tsv`.
- Index `artikel_sprak_idx` på `sprak`.
- `_tolka_post()` extraherar nu `pdf_url`, `tidskrift_namn`, `volym_nummer`, `issn`, `licens`
  och `datestamp` — fälten är nu ifyllda för artiklar hämtade via `publicera_hamta_artikel`.
- `spara_artikel()` sparar alla metadatafält inklusive de ovan nämnda.
- Schema-init sker nu vid serveruppstart med `try/except` — servern stannar kvar i MCP-klienten
  även om databasen är tillfälligt nere.
- `installera_schema` (launchd-varianten) kör `launchctl unload` innan `load` — idempotent
  vid ominstallation.
- `openai>=1.0` tillagt i `requirements.txt` (krävs för query-expansion).

### Åtgärdat

- **Bugg 1** — `publicerad=NULL` för alla artiklar: `len("%Y-%m-%d")` är 8 (inte 10), vilket gav
  `"2017-10-23"[:8] = "2017-10-"` som inte gick att tolka. Datum parsas nu med explicita längder:
  `(("%Y-%m-%d", 10), ("%Y-%m", 7), ("%Y", 4))`.
- **Bugg 2** — DDC/DDK-inkonsekvens: parametern `ddc_filter` och miljövariabeln `PUBLICERA_DDC_FILTER`
  i config-snippeten var felaktigt namngivna. Alla förekomster är nu `ddk_filter` / `PUBLICERA_DDK_FILTER`.
- **Bugg 3** — Hårdkodad personlig sökväg i konfigurationsexemplet (nu `mcp_klient_konfiguration.json`) ersatt med
  `/<absolut/sökväg/till>/`-platshållare.
- **Bugg 4** — Tre olika DDL-scheman (i `01_inventera_tidskrifter.py`, `02_synka_metadata.py` och
  `mcp_server.py`) med motstridiga kolumnnamn. Alla är nu justerade mot kanoniskt schema i
  `mcp_server.py:ensure_schema()`.
- **Bugg 5** — Felaktig Python-standardsökväg i `installera_schema`: `"../../.venv/bin/python3"`
  pekade på `~/.venv/` (existerar ej). Nu `"../.venv/bin/python3"` relativt skriptmappen,
  dvs. `~/MCP-Servers/.venv/bin/python3`.

### Konventioner (icke-bakåtbrytande)

- Interna variabler `_ddc_arg` → `_ddk_arg` och `extra_ddc` → `extra_ddk` i `_sok()`.
- Miljövariabel `PYTHON_SOKVÄG` → `PYTHON_SOKVAG` (tar bort icke-ASCII Ä).
- `_tolka_post()` har fått docstring som beskriver DC-formatet på Publicera.
- Migration-block med tydlig rubrik och datumkommentar i `ensure_schema()`.
- README utökad med sektionerna "Förutsättningar", "Daglig synk" och "Licens".

### Krävd åtgärd efter uppgradering

Kör en full omsynk för att backfilla `publicerad`-fältet för befintliga artiklar:

```
python3 02_synka_metadata.py --force
```

---

