# Funktion #8 — Nextcloud som förstklassig backend

SPDX-License-Identifier: AGPL-3.0-or-later

Designdok + byggspec för att lyfta Nextcloud från "valfri CalDAV/WebDAV" till en
**förstklassig ryggrad** för self-host: filer, kontakter, uppgifter, chatt, Deck
och dokument. Bygger på connector-ramverket
([FEATURE-CONNECTOR-FRAMEWORK.md](FEATURE-CONNECTOR-FRAMEWORK.md)) och
topologin i [SELF-HOST-STACK.md](SELF-HOST-STACK.md) / [BACKENDS.md](BACKENDS.md).

Byggs stegvis enligt [Byggordning](#byggordning) och
[Utvecklingsinstruktioner](#utvecklingsinstruktioner). Fas 4 i [ROADMAP.md](ROADMAP.md).

---

## 1. Varför

Nextcloud ligger redan i `docker-compose.yml` (profil) och används för CalDAV/WebDAV.
För en kund som vill **maximalt dataägande** är Nextcloud den självklara platsen för
filer, kontakter och chatt — utan tredjepart. Att göra den förstklassig särskiljer
Memaix på self-host-marknaden och ger "min assistent når mina Nextcloud-grejer" via
per-user-koppling.

## 2. Nyckelbeslut

1. **Allt går via connector-ramverket.** Varje Nextcloud-förmåga är en adapter bakom
   ett kapabilitets-protokoll (`FilesBackend`, `ContactsBackend`, `ChatBackend`, …).
   Inga nya specialvägar i verktygen.
2. **Öppna protokoll först.** WebDAV (filer), CardDAV (kontakter), CalDAV VTODO
   (uppgifter) — standardiserat och testbart. Nextcloud-specifika API:er (Talk, Deck,
   Notes) via deras OCS/REST-API:er.
3. **Per-user via app-lösenord eller OAuth.** Nextcloud stödjer app-specifika lösenord
   och OAuth2; per-user-koppling återanvänder token-store + `account_link`-flödet.
4. **Läs in i minnet/sök.** Nextcloud-filer och Notes indexeras i semantisk sökning
   (#2) så "fråga vad som helst" täcker dem. Kontakter matar kontaktupplösning.
5. **Sammanlänka, inte ersätt.** Deck ↔ backlog och Notes ↔ memory är *synk*, inte
   migrering — användaren kan jobba i Nextclouds egna UI.

## 3. Kapabiliteter & adaptrar

| Nextcloud | Protokoll/API | Kapabilitet (connector) | Nya MCP-verktyg |
|-----------|---------------|-------------------------|-----------------|
| Files | WebDAV | `FilesBackend` | (befintliga `files_*`) |
| Contacts | CardDAV | `ContactsBackend` | `contacts_search`, `contacts_get` |
| Tasks | CalDAV VTODO | `TasksBackend` | `tasks_list/add/complete` |
| Talk | OCS Talk API | `ChatBackend` | `chat_post`, `chat_read` (notiskanal #1) |
| Deck | Deck REST | `IssueBackend`-lik | `deck_sync` (↔ backlog) |
| Notes | Notes REST | (sync) | `notes_sync` (↔ memory) |
| Collabora/OnlyOffice | WOPI | (dokumentgen) | via `files_write` av .odt/.docx |

Prioritet: **Files → Contacts → Talk** (störst nytta), sedan Tasks/Notes/Deck,
sist dokumentgenerering.

## 4. Files (WebDAV) som förstklassig backend

En `webdav` `FilesBackend` i connector-ramverket:
- `list(path)`, `read(path)`, `write(path, content)`, `search(query, path)` mot
  `https://<nc>/remote.php/dav/files/<user>/…`.
- Auth: app-lösenord (`*_ref`) för delad resurs, eller per-user token.
- **Sökbarhet:** en indexeringshook (#2) som vid `files_write`/reindex drar in
  Nextcloud-filer i vektorindexet (respektera skip-lista/storlekstak).
- Path-säkerhet: samma `paths.py`-validering som lokal vault (ingen traversal).
- **Härdning (single-master PR 1):** felsträngar från adaptern är fast text utan URL, kontonamn eller sökväg
  (list/read/write/sök). `nc_files_write` nekar innehåll över 1 MiB (räknat i UTF-8-byte) eller som inte är text;
  `nc_files_read` läser strikt UTF-8 upp till 5 MiB (annars pekar felet på `nc_files_read_binary`). `nc_files_search`
  sväljer inga fel: ett misslyckat anrop avbryter sökningen, och mer än 200 mappar, 500 filer eller 30 s nekas med
  `too_large: narrow the path` (aldrig ett tyst delresultat); binärfiler och filer över 200 kB hoppas över.
  GET/PROPFIND försöks om högst 3 gånger med backoff; PUT aldrig efter tvetydigt utfall.

## 5. Contacts (CardDAV) → kontaktupplösning

En `ContactsBackend` som söker CardDAV-adressböcker:
- `contacts_search(query)` → `[{name, email, phone, org}]`; `contacts_get(id)`.
- **Integrationsvärde:** mail (#) och kalender kan slå upp "vem är avsändaren", och
  briefen (#1) kan visa namn istället för råa adresser. Regler (#4) kan matcha på
  "kontakt tillhör kund X".

## 6. Talk som chattkanal

En `ChatBackend` mot Nextcloud Talk (OCS):
- `chat_post(room, text)`, `chat_read(room, since)`.
- **Dubbelnytta:** registreras som **notiskanal i briefen (#1)** (`{"type":"nextcloud_talk",
  "room": "..."}`) — en helt self-hostad push-väg, och som ingång för snabbfångst
  (Talk-meddelande → regel #4 → backlog).

## 7. Deck ↔ backlog och Notes ↔ memory (synk)

- **Deck-synk:** mappa Deck-kort ↔ backlog-item (id-koppling i frontmatter);
  tvåvägs med konfliktdetektion (senast ändrad vinner + logg). Owner styr.
- **Notes-synk:** Nextcloud Notes ↔ `memory/`-noter; markdown åt båda håll.
- Synk körs via schemaläggaren (#1) eller på begäran (`deck_sync`, `notes_sync`).

## 8. ✅ Dokumentgenerering (Collabora/OnlyOffice)

`nc_generate_report(project, path, kind, audience, ...)` — kör `pm_report()`
(FEATURE-PM-ENGINE.md §5) och skriver resultatet som en riktig `.odt`-fil till
projektets länkade Nextcloud-filer. `nextcloud/docgen.py`'s `render_odt` bygger
filen för hand (zip + tre XML-filer: `mimetype`/`META-INF/manifest.xml`/
`content.xml`) — ingen `python-docx`/`odfpy`-dependency för något så här smalt
("en enkel mall", inte ett mallmotor-system). `WebDavFilesAdapter` fick en ny
`write_binary(path, data: bytes, create_only=False)` — `write_file`s `content: str` hade tvingat en
UTF-8-encode som förstört ODT:ns binära zip-data. Delning som Nextcloud-länk
(nästa steg efter att filen finns) är inte byggt — ingen `share_link`-verktyg
finns än; filen är åtkomlig genom att öppna den i Nextclouds egna filwebbläsare.

## 9. Säkerhet & integritet

- **Per-user isolering:** varje användare kopplar sitt eget Nextcloud-konto; adaptern
  väljer rätt token (connector-ramverkets `per_user`). En användare når aldrig annans.
- **Credentials serverside** via token-store/`config.secret`; aldrig mot AI:n/loggar.
- **ACL + path-validering** på filer som för lokal vault; indexering respekterar
  behörighet (semantisk sökning #2 filtrerar per roll).
- **Utgående via Utkorgen (#3):** `chat_post`, Deck-skrivningar och delningslänkar
  gate:as i review-läge.
- **Datahemvist:** allt stannar i kundens Nextcloud (self-host-löftet) — dokumentera.

## Byggordning

1. **WebDAV FilesBackend** — bakom connector-ramverket; + indexeringshook (#2).
2. **CardDAV ContactsBackend** — `contacts_search/get` + kontaktupplösning i mail/brief.
3. **Talk ChatBackend** — `chat_post/read` + registrera som notiskanal (#1).
4. **Tasks (CalDAV VTODO)** — `tasks_*`.
5. **Deck-synk / Notes-synk** — schemalagd tvåvägs.
6. **Dokumentgenerering** — mallar → .odt/.docx via WebDAV.
7. **Config + docs.**
8. **CI** — grönt.

---

## Utvecklingsinstruktioner

Förutsätter connector-ramverket ([FEATURE-CONNECTOR-FRAMEWORK.md](FEATURE-CONNECTOR-FRAMEWORK.md)).
Konventioner: se [FEATURE-PROACTIVE-BRIEF.md](FEATURE-PROACTIVE-BRIEF.md). Kör
`python -m pytest -q` från `gateway/`. HTTP-anrop injicerbara (mocka i test — ingen
riktig Nextcloud i CI).

### Steg 1 — WebDAV FilesBackend
`connectors/adapters/files_webdav.py` som uppfyller `FilesBackend`; PROPFIND för
`list`, GET för `read`, PUT för `write`, sök via listning + innehållsmatch. Auth via
injicerad HTTP-klient + credential. Registrera `ConnectorSpec(type='webdav',
capability='files')`. **Test** (`tests/test_nc_files.py`): list/read/write mot mockad
WebDAV; path-traversal blockeras (`paths.py`); stora/binära filer hoppas i sök.

### Steg 2 — Indexeringshook
Koppla WebDAV-filer till #2:s `reindex_project`/`index_upsert` (skip-lista + storlekstak).
**Test:** en indexerad Nextcloud-fil hittas via `search_all` (fejk-embedder).

### Steg 3 — CardDAV ContactsBackend
`connectors/adapters/contacts_carddav.py`; `contacts_search(query)`/`get(id)` via
REPORT/PROPFIND, parsa vCard (återanvänd `vobject`). MCP-verktyg `contacts_search`,
`contacts_get` (via `_tool_call`). Kontaktupplösning: en hjälpare `resolve_sender(email)`
som mail/brief kan kalla. **Test** (`tests/test_nc_contacts.py`): sök på namn/e-post
mot mockad vCard-respons; resolve returnerar namn för känd adress.

### Steg 4 — Talk ChatBackend
`connectors/adapters/chat_nextcloud_talk.py`; `post/read` via OCS (`OCS-APIRequest`-
header). MCP-verktyg `chat_post`/`chat_read`. Registrera `{"type":"nextcloud_talk"}`
som notiskanal i #1:s `build_channels`. Utgående `chat_post` går via Utkorgen (#3).
**Test** (`tests/test_nc_talk.py`): post POST:ar rätt payload; notiskanal levererar via
mockad klient; review-läge köar istället för att posta.

### Steg 5 — Tasks (CalDAV VTODO)
`connectors/adapters/tasks_caldav.py`; `tasks_list/add/complete`. **Test:** VTODO
skapas/listas mot mockad CalDAV.

### Steg 6 — Deck / Notes-synk
`nextcloud/sync.py`: `deck_sync(project)` och `notes_sync(project)` med id-koppling i
frontmatter + konfliktregel (senast ändrad + logg). Körs via schemaläggaren (#1) eller
verktyg (owner). **Test** (`tests/test_nc_sync.py`): nytt Deck-kort → backlog-item;
ändring på båda håll → konflikt loggas, senast ändrad vinner.

### Steg 7 — Dokumentgenerering
✅ `nc_generate_report` — `pm_report()`-rollup → `.odt` (via
`nextcloud/docgen.py::render_odt`, hand-byggd zip+XML) → `write_binary` till
WebDAV. **Test** (`tests/test_docgen.py`, `tests/test_nc_docgen_server.py`):
en statusrapport skrivs som fil i mockad WebDAV; innehållet är giltig,
välformad XML; specialtecken XML-escapas korrekt.

### Steg 8 — Config + docs
Utöka `acl.example.yaml` med Nextcloud-resurser (files/contacts/tasks/talk) och
`defaults.nextcloud_base_url` (SELF-HOST-STACK.md). Registrera doket i `docs/INDEX.md`
(gjort); länka från SELF-HOST-STACK.md.

### Steg 9 — Kör allt
`cd gateway && python -m pytest -q` + `python3 scripts/check-docs-index.py`.

### Acceptanskriterier
- [x] `files_*` fungerar mot Nextcloud WebDAV via connector-ramverket; filerna blir sökbara (#2)
      (som `nc_files_*`, en *ytterligare* filkälla vid sidan av lokal vault, se §4/registry.py).
- [x] `contacts_search` löser upp avsändare så brief/mail kan visa namn istället för adress.
- [ ] `chat_post`/`chat_read` mot Talk — **medvetet nedprioriterat** (användarbeslut: "prioritera
      ned talk"), inte glömt. Ingen `ChatBackend`-adapter finns än.
- [x] Tasks (VTODO), Deck-synk och Notes-synk fungerar med konfliktregel (senast ändrad vinner)
      och owner-styrning.
- [x] Per-user: varje användare når bara sitt eget Nextcloud-konto; credentials aldrig mot AI:n.
- [x] Path-traversal blockeras (`paths.validate_relative_path`, även på det nya `write_binary`);
      hela sviten (767 tester) + docs-index grön. Utgående-via-Utkorgen gäller `chat`/delning, som
      inte är byggda än (se ovan) — Deck-synk är en dubbelriktad synk, inte en enkelriktad utgående
      åtgärd, så den routas inte genom Utkorgen (annan risk-profil, se `nextcloud/sync.py`).

### Ett enda filspår (single file store) — tillägg

Bakgrund: `files_*` (valv) och `nc_files_*` (Nextcloud) är medvetet två verktygsytor (§4). Men för ett
projekt som ska ha sina dokument i Nextcloud hamnade AI-klienter ändå i valvet, så filerna låg på två
ställen. Detta tillägg gör Nextcloud till det enda stället för *användarfiler* — utan att röra valvets
roll för minne/backlog/PM (`memory/`, `backlog/`, `pm/`, onboarding), som fortsatt ligger där.

- **Nytt projekt:** när `nextcloud_provision` är konfigurerat (och `require_files: true` vill man ha),
  skapar `project_create` Nextcloud-kontot *och* sätter `single_file_store: true` i projektets acl-post.
  Utan provisionering är beteendet oförändrat.
- **Spärr:** `files_write` nekar användarfiler i projekt med `single_file_store: true` **och** en
  `files`-resurs, med ett fel som pekar på `nc_files_write`/`nc_files_write_binary`. Owner-styrda
  state-sökvägar släpps igenom som förut. Läsning (`files_read/list/search`) är oförändrad, så gamla
  filer går att läsa under migreringen. Flaggan utan `files`-resurs gör ingenting (inget projekt kan
  bli utan skrivplats).
- **Befintliga projekt:** opt-in. Sätt `single_file_store: true` i `acl.yaml` först *efter* migreringen.
- **`nc_files_write`:** skapar saknade mappar; ny parameter `create_only` (HTTP `If-None-Match: *`)
  vägrar skriva över.
- **Binärt:** `nc_files_write_binary` (base64, `create_only` som standard) och `nc_files_read_binary`
  (base64 + sha256 för verifierad återläsning). Tak 5 MiB via MCP; större filer via webb-uppladdningen
  (`/app/api/files/upload`, redan no-overwrite).
- **Migrering:** `scripts/migrate_vault_files_to_nextcloud.py PROJEKT [--apply]` (`files_migrate.py`).
  Torrkörning som standard, skriver aldrig över (olika innehåll rapporteras som `conflict`), läser
  tillbaka och jämför sha256, och raderar aldrig källan.
- **Ej gjort:** PDF-*generering* sker hos klienten (verktygen sparar färdiga bytes); Nextcloud-versionering
  är en Nextcloud-inställning som inte kontrolleras av gatewayen.

---

### Flytt, radering och soptunna (fas 1)

Bakgrund: klienter ska kunna flytta och "radera" filer i Nextcloud utan att något kan gå förlorat. Fas 1
gäller bara Nextcloud-lagret (valvsverktygen kom i fas 2, nedan; purge och den valfria automatiska rensningen kom i fas 3, nedan; ingen spegling).

- **`nc_files_move(project, from_path, to_path, overwrite=false, check_references=false, protected=false)`**
  (collaborator). Nekar om målet finns; med `overwrite=true` flyttas det gamla målet *först* till soptunnan
  (bara fil över fil). Skapar saknade mappar. Källa = mål, mål inuti källan och tom/rot-sökväg nekas.
  MOVE skickas alltid med `Overwrite: F` och en egen längre timeout (10 s anslutning, 120 s läsning; bara för MOVE).
  "Mål inuti källa" gäller bara verklig prefixrelation på hela sökvägskomponenter; ett rent skiftlägesbyte
  (`Rapport.md` -> `rapport.md`) är en vanlig flytt (Nextcloud är skiftlägeskänsligt) medan ett rent unicode-formsbyte
  (NFC/NFD) är samma sökväg och nekas. En mapp som innehåller en skyddad fil kräver `protected=true` (samma
  `walk_tree`-kontroll som vid radering, tak 10 000 poster och 500 mappar, fail closed). Svaret ger gamla och nya
  sökvägen, hur många delningar som berörs (antal per typ + utgångsdatum, aldrig token/URL; en delning följer
  filen vid MOVE) och, bara med `check_references=true` (av som standard: 406 anrop för en flytt var för dyrt),
  best effort vilka textfiler som nämner den gamla sökvägen (högst 100 filläsningar under 200 kB, högst 100
  listade mappar, högst 20 träffar, annars `partial: true`).
- **`nc_files_delete(project, path, reason, recursive=false, expected_count=null, protected=false)`**
  (collaborator) raderar *aldrig* på riktigt: objektet flyttas till `.trash/<UTC ÅÅÅÅMMDDTHHMMSSZ>-<trash_id>/<ursprunglig
  sökväg>` i samma konto. `reason` krävs (1-500 tecken). En mapp kräver `recursive=true` *och* `expected_count`
  lika med det verkliga antalet filer; annars returneras `{deleted: false, count, sample (högst 20), needs}` och
  inget händer. Trädet räknas med Depth-1-PROPFIND, tak 10 000 poster och 500 listade mappar (felet börjar med
  `too_large`; ta mappen i mindre delar; vid en flytt: flytta innehållet i delar eller be en ägare höja taket); över taket nekas anropet (fail closed). Sökvägen i soptunnan får inte
  överstiga 1 024 tecken; kontrolleras *före* delningar återkallas eller något flyttas.
  Ordning: (1) räkna och validera; MOVE:ens Destination byggs och kontrolleras och `.trash`-mapparna skapas redan här,
  före allt som ändrar något, (2) återkalla ALLA delningar (OCS: användare 0, grupp 1, länk 3, e-postlänk 4,
  övriga) på objektet och allt under det, (2b) skriv soptunnans post som `pending`, (3) MOVE till `.trash`, (4) lista delningar på den nya
  platsen igen och återkalla det som finns kvar; går det inte att verifiera eller återkalla flyttas objektet tillbaka
  och anropet nekas (fail closed), (5) gör posten `active`. Misslyckas (5) flyttas objektet tillbaka;
  misslyckas (3) ligger delningarna kvar återkallade och felet anger hur många. Posten är alltså skriven *före* MOVE:
  en flytt som servern slutför efter klientens timeout lämnar aldrig ett objekt i `.trash` utan post. `pending`
  tas bort bara när flytten säkert inte skett (HTTP-svar, källan kvar, målet saknas) eller har flyttats tillbaka;
  efter ett transportfel/timeout är "källan finns kvar" *inte* bevis (läget är osäkert och posten behålls). Finns det
  unika målet i `.trash` har flytten skett. Efter ett fel i MOVE (t.ex. timeout
  efter lyckad flytt) läses faktiskt läge från lagringen (källa och mål) innan felet väljs: flytten slutförs om den
  skett, "not found" om källan försvunnit (t.ex. en kapplöpande radering), och ett fast fel som säger att läget är
  osäkert om det inte går att avgöra. Utan (2) skulle en raderad fil förbli läsbar för mottagarna; `shares_revoked`
  räknar per typ (`public`, `email`, `user`, `group`, `other`) plus `count` och `expires`. Delningar av
  *föräldramappen* (t.ex. projektets huvudmapp) berörs inte, och `trash_restore` återskapar inga delningar. Adaptern har en enda WebDAV-`DELETE`, `purge_trash` (fas 3, se "Rensa soptunnan"), som bara accepterar `.trash/<stämpel>-<id>`;
  utöver den är den enda HTTP DELETE som skickas OCS-återkallelsen av en delning.
- **`trash_list(project, limit=100, offset=0)`** (collaborator): projektets aktiva poster (trash_id, store
  (`nextcloud` eller `vault`, fas 2),
  original_path, kind, file_count, deleted_by, client_id, deleted_at, reason, purge_after, shares_revoked, status).
  `status` är `active`, `pending_stale` för en radering vars flytt lämnades osäker och är äldre än 5 minuter (posten
  har `original_path`; `trash_restore` återkallar delningar på objektet i `.trash` först; finns objektet inte där behålls
  posten och felet säger det, ingenting tas bort automatiskt), eller `restoring_stale` för en post vars återställning påbörjades för mer än 5 minuter
  sedan utan att slutföras; den kan återställas på nytt (nya försöket tar över claimen atomärt). Under de första
  5 minuterna av en pågående återställning syns posten inte. Vid ett oväntat fel eller ett misslyckat MOVE släpps claimen direkt; är läget osäkert (storage svarar inte) behålls den medvetet och posten blir `restoring_stale` efter 5 minuter.
  Ett annat projekts soptunna syns aldrig.
- **`trash_restore(project, trash_id, to_path=null)`** (collaborator): flyttar tillbaka (samma bytes). Nekar om
  målet är upptaget. Inga delningar återställs. Är soptunneobjektet borta men målet finns och posten står som
  `restoring_stale` slutförs återställningen (en tidigare `to_path` sparas inte; kontrollen gäller bara den nuvarande). Projektägaren (och admin) återställer allt; en collaborator
  bara sina egna raderingar. Okänt id och en annan projekts id ger samma svar ("no such trash entry").
- **Poster:** egen SQLite-fil (`MEMAIX_TRASH_DB`, standard `memaix-trash.db` i datakatalogen), tabellen `trash`
  med index på `(project, status)`. `purge_after = deleted_at + 14 dagar` räknas av servern; klienten kan inte
  påverka den. Posterna ligger varken i valvet eller i Nextcloud, så ingen filverktyg kan ändra dem.
  `client_id` hämtas ur den verifierade OAuth-token, aldrig ur verktygsargument.
- **`.trash/` är reserverat:** en sökvägskomponent som är exakt det normaliserade namnet `.trash`, på VILKET djup som helst, nekas (skiftläge, unicode-former, nollbredd,
  efterföljande punkt/blank, backslash, `..`, `//`) i *adaptern* (`_safe_rel`), så läsning, skrivning, sök, delning,
  uppladdning, rapportgenerering, flytt och radering alla stoppas av samma kod. Rotlistan och sök-/walk-vandringen
  döljer mappen och sökindexet indexerar den aldrig. Bara `trash_restore` och `trash_purge` (via adapterns privata trash-metoder `restore_from_trash`, `stat_trash`, `purge_trash`) når den.
- **Skyddade sökvägar (en regel Mal antog utifrån specens punkt 4 och 7):** första komponenten `decisions` eller
  `agent`, eller ett filnamn (valfri komponent) som matchar `-approved` eller `-draft-<siffra>`, kräver
  `protected=true`. Gäller både flytt och radering, både källa och mål, och vid mapp-radering även filer inuti.
  Jämförelsen är skiftläges- och unicode-vikt. Listan är konstanterna `PROTECTED_FIRST_COMPONENTS` och
  `PROTECTED_NAME_PATTERNS` i `tools/nc_trash.py`. `trash_restore` till en annan `to_path` får inte landa i en
  skyddad sökväg.
- **Tidslinje och sök:** `nc_files_move` och `nc_files_delete` loggas i tidslinjen; ångra = flytta tillbaka
  respektive `trash_restore` (samma roll- och skyddskontroller). Ett torrkört mapp-anrop loggas inte. Sökindexet
  tar bort gamla sökvägen och indexerar nya för det som redan var indexerat (`nc_file`). Att ångra en
  överskrivande flytt för inte tillbaka det gamla målet; ta det ur soptunnan.
- **Ej gjort / gäller (begränsningar):**
  - Delas den Nextcloud-mapp som projektet bor i med andra Nextcloud-användare ser de `.trash`; gatewayn kan inte förhindra det.
  - Soptunnans databas (`MEMAIX_TRASH_DB`) måste med i backup; utan den går inget i `.trash` att återställa.
  - Återställda filer indexeras inte om (kör `search_reindex` eller skriv filen igen).
  - Att ångra en överskrivande flytt för inte tillbaka det gamla målet; ta det ur soptunnan.
  - `nc_files_write` och `nc_files_write_binary(create_only=false)` kunde i fas 1 skriva över skyddade filer; stängt i fas 2, se "Skrivning över skyddade filer" nedan.
  - Alla delningar på ett raderat objekt tas bort och inga delningar återställs vid restore.
  - `.Trash`, `.TRASH` och andra skrivningar av `.trash` nekas som reserverat namn (skiftlägesokänsligt, på alla djup). Delningar av föräldramappen berörs inte.
  - Procent-kodade varianter som `%2etrash` behandlas som literalt namn och blir en vanlig mapp (de nekas inte, men når aldrig `.trash`).
  - Omförsöket vid 423 Locked är bara testat mot fejken; Nextcloud gav inget 423 i parallella prov.
  - Claim-tiden för en återställning lagras i kolumnen `claim_at`; `restored_at` är bara den verkliga återställningstiden. Fas 3 lade till kolumnerna `purged_at` och `purged_by`; en befintlig `trash.db` (fas 1/2) migreras automatiskt och idempotent vid start (`ALTER TABLE ... ADD COLUMN`, raderna orörda), ingen databas behöver tas bort.
  - Efter en flytt av en mapp indexeras högst 200 filer om (`REINDEX_MOVE_MAX`); övriga tas bort ur indexet utan att läsas om och loggas.
  - Kostnadstak: referenssökning och mappträd-räkning har små tak (se ovan); ingen ny kvotinfrastruktur.
- **Ej gjort:** spegling/`sync_mode`,
  återindexering av återställda filer (kör `search_reindex`-flödet eller skriv filen igen).

### Skrivning över skyddade filer (fas 2, del A)

`files_write`, `nc_files_write` och `nc_files_write_binary` har den valfria parametern `protected` (standard `false`,
bakåtkompatibel). Skriver anropet över en BEFINTLIG fil vars sökväg är skyddad (samma regel och samma funktion
`is_protected` som för flytt och radering: första komponenten `decisions` eller `agent`, eller ett filnamn som matchar
`-approved` / `-draft-<siffra>`, skiftläges-, unicode- och nollbreddsvikt) krävs `protected=true`; annars nekas anropet
med ett fast fel som nämner flaggan. NYA filer i skyddade mappar skapas utan flagga (beslut och utkast är append-only),
och `create_only=true` går alltid. Spärren är atomär, inte stat-sedan-skriv: utan flagga skrivs en skyddad sökväg med
exklusiv skapning (Nextcloud: `If-None-Match: *`; valvet: `O_CREAT|O_EXCL`), så en fil som dyker upp mitt i skrivningen
aldrig skrivs över. Valvet kontrollerar alla stavningar (som skriven, normaliserad lexikalt och upplöst), så en
symlänk in i `decisions/` ser skyddad ut. Samma spärr på text och binärt, i båda lagren.
Även `nc_generate_report` följer spärren: `protected=true` krävs för att skriva en rapport över en BEFINTLIG skyddad fil
(samma regel och samma felsträng som `nc_files_write`); en vanlig rapportväg skrivs över som förut, och en ny skyddad
sökväg skapas utan flagga. En sökväg som inte går att validera skrivs alltid exklusivt (stänger, öppnar aldrig).
Webbuppladdningen (`put_stream`, `If-None-Match: *`) skriver aldrig över. Andra skrivvägar som granskats: `nc_tasks`,
`notes_sync` och `deck_sync` skriver uppgifter, anteckningar och kort via CalDAV/Notes/Deck, inte filer; `files_migrate`
skapar bara (`create_only`); valvets egna verktyg (`memory_*`, `backlog_*`, `pm_*`, onboarding) skriver till sina
state-sökvägar, som aldrig är `decisions/` eller `agent/`.

### Flytt, radering och soptunna: valvet (fas 2)

Samma semantik som fas 1, för det lokala valvet. Implementation: `tools/vault_trash.py` (verktygen
`files_move`/`files_delete` och `trash_restore` för båda lagren).

- **`files_move(project, from_path, to_path, overwrite=false, protected=false)`** och
  **`files_delete(project, path, reason, recursive=false, expected_count=null, protected=false)`** (collaborator;
  reader nekas). `files_delete` raderar aldrig: objektet flyttas med `os.rename` till
  `<valv>/.trash/<UTC-stämpel>-<trash_id>/<ursprunglig sökväg>`. Mapp: `recursive=true` och `expected_count` krävs,
  annars bara antal och urval. `reason` 1-500. Tak: 10 000 poster, 500 mappar, djup 64 (fail closed, felet börjar med
  `too_large`). `overwrite=true` skickar det gamla målet till soptunnan först (bara fil över fil). `protected` som i
  fas 1. Svar och felsträngar innehåller aldrig sökväg, reason, OS-felstext eller innehåll.
- **State nekas, för alla roller:** `memory/`, `backlog/`, `pm/` och `shared/onboarding-interview.md` kan aldrig
  flyttas eller raderas (de har egna verktyg `memory_*`/`backlog_*`/`pm_*` som validerar), inte heller profilfiler
  (`shared/om-*.md`), reserverade namn (`.git*`, `.memaix*`, `.trash`) eller per-användar-/systemkataloger. Testet är
  `vault_fs.is_owner_write_only`, som över-blockerar (skiftläge, unicode, nollbredd, 8.3-namn) och därför bara används
  för att NEKA. Både källa och mål prövas, i alla stavningar (`vault_fs.check(user_facing=True)` som skriven och upplöst,
  plus `write_spellings`), före varje existenskontroll och före varje biverkan. En mapp skannas: innehåller den ett
  state-, profil- eller reserverat namn, en symlänk eller en specialfil nekas hela mappen, och vid flytt prövas varje
  post även på sin NYA plats (en mapp kan inte flyttas till `shared` och där skapa `om-*.md`).
- **Symlänkar följs aldrig:** varje katalog på vägen öppnas med `O_NOFOLLOW` via filbeskrivare och flytten är
  `os.rename(src_dir_fd=, dst_dir_fd=)`, så en länk som byts in efter kontrollen nekas i stället för att följas
  (inget omlöses). Källa, mål, någon komponent eller något inuti en mapp som är en länk nekas. Efter flytten kontrolleras
  att källan saknas och målet finns; vid fel läses faktiskt läge innan felet väljs.
- **Ordning (som fas 1):** validera, skapa `.trash/<stämpel>-<id>/` (ny mapp, får inte finnas), skriv posten som `pending`,
  flytta, verifiera, gör posten `active`. Misslyckas aktiveringen flyttas objektet tillbaka. En krasch mellan flytt och
  post lämnar en `pending`-post (syns som `pending_stale` efter 5 minuter, kan återställas). Inget anrop till
  `unlink`/`rmtree` finns i modulen (riktig radering ligger bara i `tools/vault_purge.py`, fas 3). Den enda borttagningen är `os.rmdir` av EN tom mapp i taget (djupast först, via
  katalogbeskrivare, aldrig rekursivt) som ett nekat `files_delete` just skapat under `.trash`; en mapp som inte är tom
  lämnas. Tomma `.trash`-mappar efter en återställning blir kvar (fas 3 städar dem inte heller; det är ogjort).
- **Race och lås:** ett lås per valv (`vault_fs.vault_lock`) tas av `files_move`, `files_delete`, `trash_restore` och
  `files_write`. Det gäller bara inom en process; gatewayn kör EN process (`uvicorn.run` utan `workers`) och FastMCP kör
  synkrona verktyg direkt på händelseloopen, så verktygsanrop körs i praktiken efter varandra; trådar finns bara för
  webbuppladdningen (`run_in_threadpool`). Flytten är `renameat2(RENAME_NOREPLACE)` via ctypes där den finns (Linux, glibc
  2.28+): ett mål som dyker upp mellan kontrollen och flytten ersätts aldrig utan ger "destination already exists"
  (vid `overwrite=true` står det att det gamla målet redan ligger i soptunnan). Där funktionen saknas (macOS, äldre
  kärna eller filsystem utan flaggan: `ENOSYS`/`EINVAL`) används kontrollen följd av `os.rename`; då kan en ANNAN process
  som skapar målet inom mikrosekunderna emellan få det ersatt (inte via gatewayns egna verktyg). Samma filsystem krävs;
  `EXDEV` ger ett fast fel, aldrig kopiera+radera. Renameat2-vägen är testad med en simulerad kärna och, på Linux, mot den
  riktiga funktionen i testsviten; den är inte körd mot någon driftkärna ännu.
- **Samma objekt:** är målet samma objekt som källan (andra skiftläget eller Unicode-formen på ett filsystem som viker
  dem, eller en hårdlänk; jämförs på inod, inte på antagande om filsystemet) nekas flytten med en tydlig text och ingenting
  skickas till soptunnan. En mapp som flyttas in i sig själv under annan stavning ("destination is inside the source
  folder") fångas på samma sätt. Skiftlägesbyte görs i två steg via ett tillfälligt namn.
- **`.trash` är reserverat i valvet** (`vault_fs.is_reserved`, normaliserat exakt `.trash` samt `TRASH~1`, på alla djup):
  inga andra files_*-verktyg, ingen listning (`iter_dir`/`iter_files`), ingen sökning och ingen indexering når eller visar
  det. Bara `vault_trash` når det, via katalogbeskrivare. Namnet är reserverat i valvets rot och på alla djup: en
  befintlig mapp som heter `.trash` (t.ex. från Obsidian) blir osynlig för listning och sökning och kan inte läsas eller
  skrivas med files_*-verktygen; döp om den i valvet innan verktygen används. Git: `.trash/` läggs i `.git/info/exclude` och `**/.trash`
  undantas vid `git add -A`, så soptunnan hamnar aldrig i valvets git-historik. En fil som var spårad och flyttas till
  soptunnan syns som borttagen vid nästa commit; dess tidigare innehåll finns kvar i git-historiken.
- **`trash_list`** visar båda lagren (fältet `store`: `vault` eller `nextcloud`). **`trash_restore`** väljer lager efter
  posten; Nextcloud-backenden byggs bara för en Nextcloud-post (ett valvsprojekt utan Nextcloud fungerar). Behörighet
  som i fas 1: ägare/admin allt, annars bara den som raderade. Återställning till upptaget mål nekas; `to_path` får inte
  vara skyddad, state, profil eller reserverad; en mapp i soptunnan skannas igen före återställning. Inga delningar finns i valvet.
- **Tidslinje och sök:** `files_move`/`files_delete` loggas; ångra = flytta tillbaka respektive `trash_restore`
  (samma spärrar, samma roller). Sökindexet (`file`) följer med flytt och radering för det som redan var indexerat;
  `.trash` indexeras aldrig. Återställda filer indexeras inte om.
- **Ej gjort:** `sync_mode`, spegling; versionshantering. (Rensning och automatisk rensning: se fas 3 nedan.)
  `single_file_store`-projekt får använda `files_move`/`files_delete` utan `_guard_single_store`: de skapar inget nytt
  innehåll utan flyttar bara filer som redan ligger i valvet (beslut: lämnat så).

### Rensa soptunnan (purge) (fas 3)

Det enda som någonsin raderar på riktigt, och därför byggt i två halvor som aldrig möts i ett anrop. Implementation:
`tools/trash_purge.py` (begäran, utförande, auto-purge), `tools/vault_purge.py` (valvet), `WebDavFilesAdapter.purge_trash`
(Nextcloud), `TrashStore` (poster, claim). **Oåterkalleligt:** efter en purge finns objektet inte kvar i Memaix och går inte
att återställa; purge loggas i audit men registreras aldrig i tidslinjen och kan inte ångras med `timeline_undo`.

- **`trash_purge(project, trash_id)`** (MCP, ägare; admin räknas som ägare): *raderar inte*. Den validerar och lägger en
  åtgärd i utkorgen (`tool="trash_purge"`, `args={"trash_id": ...}`, giltig i 24 timmar) och svarar
  `{pending: true, action_id, preview}`. Valideringen: posten finns för DET projektet (en annan projekts id svarar exakt som
  ett okänt), status `active`, `pending_stale` (väntande i över 5 min) eller `purge_incomplete`, och serverns UTC-klocka är
  minst 14 dagar efter `deleted_at` (`PURGE_MIN_DAYS = 14`, en konstant som varken går att konfigurera eller skickas från
  en klient; tidigast gäller det senare av lagrade `purge_after` och `deleted_at + 14 dagar`, så en ändrad rad kan inte
  förkorta väntan). För tidigt svarar ett fast fel med tidigaste tidpunkt. Finns redan en väntande åtgärd för samma
  `trash_id` returneras den (idempotent). Förhandsvisningen (`preview`) har `original_path`, `kind`, `file_count`, `store`,
  `deleted_by`, `deleted_at`, `purge_after` och varningen "Detta tar bort objektet permanent", aldrig filinnehåll.
- **Godkännande: bara en människa i webbgränssnittets utkorg** (eller anslagstavlans utkorg: båda kräver den signerade
  session-cookien, aldrig en MCP-token). `outbox_approve` över MCP och elicitation nekas för `trash_purge` på samma sätt
  som för utgående mejl (`_WEB_ONLY_TOOLS` i `server.py`): åtgärden ligger kvar. Rollen som får godkänna är ägare
  (`outbox/policy.py`, `APPROVAL_ROLE`); en läsare eller medarbetare ser den inte ens i listan. Modellen som bad om purge
  kan alltså inte godkänna den själv; däremot får samma person (ägaren) begära via en AI-klient och godkänna i webben,
  det är flödet. Avvisa fungerar som för andra åtgärder. En åtgärd som ingen godkänt inom 24 timmar är död: utföraren
  nekar en utgången (eller saknad/trasig) `expires_at`, och inget raderas.
- **Utförande** (`outbox/execute.py` -> `purge_trash_entry`): allt valideras OM vid godkännandet (godkännaren är ägare enligt
  `decided_by`, åtgärden ung nog, posten finns för projektet och har rätt status, klockan är 14 dagar, och `trash_path` har
  exakt formen `.trash/<UTC ÅÅÅÅMMDDTHHMMSSZ>-<16 hex>/<ursprunglig sökväg>` där id:t är postens och resten är `original_path`
  och stämpeln ett riktigt datum; annars "the trash record is inconsistent" och inget raderas). Därefter claim: `active`/
  `pending_stale`/`purge_incomplete` -> `purging` (atomiskt i SQL, klocktesten ingår i claimen, `claim_at` stämplas).
  `trash_restore` nekas för `purging`, `purged` och `purge_incomplete`. Sedan raderas ENBART mappen `.trash/<stämpel>-<id>`
  (inte `.trash`, inte föräldrar):
  - **Valvet** (`tools/vault_purge.py`, den enda modulen i *valvskoden* (`tools/`, `vault_fs` och `web/api/files*`) med `unlink`/`rmdir`; ett test bevisar det. Det gäller inte hela `src`: `access_admin.py` tar bort ett nyskapat valv med `rmtree` om projektskapandet misslyckas (ett test låser att det bara kan träffa det nya valvet), och temp- och hemlighetsfiler tas bort på andra ställen): katalogbeskrivare med
    `O_NOFOLLOW|O_DIRECTORY`, `unlink`/`rmdir` med `dir_fd`, aldrig en sökväg. En symlänk inuti tas bort själv, aldrig dess
    mål (utanför valvet, state, `.trash`). Är `.trash` eller `.trash/<unik>` en symlänk eller inte en katalog nekas allt.
    Ett första pass räknar utan att röra något: över taken (10 000 poster, 64 nivåer) svarar `too_large` och inget är raderat;
    taken gäller även under raderingen. Första oväntade post (fifo, enhet) stoppar. Valvlåset hålls under hela purgen.
  - **Nextcloud**: `WebDavFilesAdapter.purge_trash(".trash/<stämpel>-<id>")`, en WebDAV `DELETE`, exakt den formen (skiftläge,
    unicode, `..`, `//`, nästlad `.trash`, tom sökväg och bara `.trash` nekas innan något skickas). Adaptern har ingen annan
    DELETE än OCS-återkallelsen. **Nextclouds egen papperskorg** (`files_trashbin`) kan behålla en kopia av det en DELETE tar
    bort, beroende på Nextclouds inställning; det styr inte gatewayn, så rensa den i Nextcloud om kopian inte ska finnas kvar.
  - **Slutstatus:** lyckad radering ger `purged` med `purged_at`/`purged_by` (godkännaren; `system:auto-purge` vid auto-purge);
    raden BEHÅLLS (spårbarhet). Misslyckas den utan att något raderats: tillbaka till föregående status (`active`, eller
    `pending` om den var det). Misslyckas den halvvägs, eller är utfallet osäkert (timeout mot Nextcloud, ett avvisat
    mappanrop som kan ha varit delvis): `purge_incomplete`. Det syns i `trash_list` för ägaren, kan inte återställas (innehållet
    kan vara ofullständigt) och kan purgas igen med en ny begäran. En `purging` äldre än 5 minuter (processen dog) visas och
    behandlas som `purge_incomplete`. Efter ett fel läser Nextcloud-vägen om objektet finns kvar (`stat_trash`): är det
    borta räknas purgen som klar, men bara om en purge av oss redan hade börjat (föregående status `purging` eller
    `purge_incomplete`). **"Redan borta" är sanning bara då:** en post som var `active` eller `pending` och vars objekt saknas
    (ändrat lager, sökväg, konto eller bas-URL, eller en flytt som aldrig kom fram) blir aldrig `purged`: felet "the object is not
    where the record says it is; nothing was deleted" och posten är kvar som den var. Ett försök där anslutningen aldrig kom fram
    (`storage unreachable`, inget kan ha skickats) lämnar posten som den var; ett uteblivet svar efter sändning (läs-timeout,
    avbruten anslutning, 5xx på en mapp) ger `purge_incomplete`. En gammal `purging`-claim som misslyckas utan att något raderats
    blir `purge_incomplete` (aldrig kvar som `purging` utan claim-tid). Ogiltiga datum i en post ger den fasta texten "the trash
    record is inconsistent", aldrig databasvärdet. Ett godkänt förslag lever dessutom högst 24 timmar från `created_at`, oavsett
    lagrad `expires_at` (saknad eller trasig `created_at` nekas). Förhandsvisningen ersätter bidi-kontrolltecken i sökvägen med `<U+XXXX>`.
  - **Felsträngar** och audit innehåller aldrig sökvägar, anledningar, innehåll eller URL:er (fasta texter; detaljerna går till gatewayns logg).
- **`trash_list`** visar nu `purge_eligible` (sant när 14 dagar gått) och `purge_after`; ägaren ser också `purge_incomplete`
  och med `include_purged=true` de rensade posterna (`purged_at`, `purged_by`). Andra som ber om `include_purged` nekas.
- **Klockan:** serverns UTC-klocka (`datetime.now(timezone.utc)`) i `trash_store`/`trash_purge`; ingen klientparameter
  når den. Testerna injicerar klockan (aldrig `sleep`).
- **Schema och migrering:** kolumnerna `purged_at` och `purged_by` finns i `CREATE TABLE` för nya databaser och läggs till i en
  befintlig `memaix-trash.db` av `TrashStore._migrate` (`PRAGMA table_info` + `ALTER TABLE ... ADD COLUMN`, idempotent,
  tål ett samtida försök, tappar inga poster). `status` har ingen CHECK, så inga tabellombyggen behövs.
- **Automatisk rensning (valfri, AV som standard):** `trash_auto_purge: true` i projektets acl.yaml-post (en riktig YAML-boolean:
  `"true"`, `1` eller annat betyder AV, med en varning i loggen vid start). En bakgrundsloop (`_BACKGROUND_LOOPS`, sektionen `trash`,
  är installerad som standard men gör ingenting för ett projekt utan flaggan; stäng av hela loopen med `memaix.trash.auto_purge_enabled: false`)
  körs var 60:e minut och rensar poster med `now >= purge_after + 24 h` (och minst 14 dagar + 24 h efter `deleted_at`),
  status `active` eller `pending_stale`, högst 50 poster per körning (totalt), genom exakt samma `purge_trash_entry` och
  omvalidering, med `purged_by="system:auto-purge"` och en audit-rad per post. Loopen kastar aldrig: en post som fallerar loggas
  och nästa tas. **Ingen utkorg och ingen mänsklig bekräftelse per post**: ägarens förhandsbeslut är flaggan, så sätt den bara
  om ägaren vill att soptunnan tömmer sig själv. Inget mer än flaggan går att styra (marginalen och taket är konstanter).
  Den försöker också igen på `purge_incomplete`-poster (samma validering, marginal och tak). **Felgräns och backoff:** ett projekts körning
  avbryts efter 5 misslyckade poster, eller direkt vid första `storage unreachable` (en rad i loggen; ingen backoff, lagringen var felet, inte posterna).
  En post som fallerat noteras i ett minne i processen (id -> tidigast nästa försök, 6 timmar) och hoppas över under tiden; poster som aldrig
  fallerat tas före poster vars backoff gått ut, så en trasig post äter inte taket 50 och fyller inte audit med 50 rader i timmen. Minnet
  är begränsat (2000 poster) och försvinner vid omstart. Nextclouds papperskorg kan behålla kopior av det som raderas (se ovan).
- **Rate limit, roller, audit:** som övriga verktyg (`_rl`, `_audited`). Begäran loggas som `trash_purge`, utförandet som
  `outbox_execute:trash_purge` (ok, felsträng utan innehåll).
- **Ej gjort:** städning av tomma `.trash`-mappar efter en återställning; `purged`-rader rensas aldrig ur databasen.

**Förtydliganden efter granskning (PR #269):**

- `create_only` har olika standard: `nc_files_write` (text) = `false` (skriver över, som tidigare), `nc_files_write_binary` = `true` (skriver aldrig över om man inte uttryckligen anger `false`).
- `files_write`-spärren undantar bara exakt `memory/`, `backlog/`, `pm/` och `shared/onboarding-interview.md` (skiftlägeskänsligt, exakt). Den kontrolleras mot både den skrivna och den upplösta sökvägen. `vault_fs.is_owner_write_only` används inte för att *tillåta* skrivning eftersom den medvetet över-blockerar (case/unicode-vikning, 8.3-namn).
- `single_file_store` måste vara en YAML-boolean. Andra värden ("true", 1) ger fel i stället för att tyst stänga av spärren.
- Migreringen hoppar över owner-state, per-användarprofiler (`shared/om-<user>.md`) och symlänkar. Filer över 50 MiB rapporteras som `too_large` och laddas aldrig upp (de kan inte verifieras via återläsning); använd webbuppladdningen. Ett fel på en fil avbryter inte rapporten.
- Skrivning går PUT-först; mappar skapas (MKCOL) bara om föräldern saknas (409/404). MKCOL som svarar 423 Locked (race) görs om med kort backoff.
- `nc_files_read_binary` kontrollerar storlekstaket (5 MiB via MCP) mot Content-Length och under strömningen innan hela filen laddas ned.
- Känd begränsning: rate limit räknar anrop, inte byte (upp till 60 × 5 MiB per minut och användare).

## Framtided arbete
- Nextcloud som SSO/identitetskälla (koppla `oauth_sub` ↔ Nextcloud-användare).
- Full-text-sök via Nextcloud egna index istället för att dra ner filer.
- Bevaka Nextcloud-aktivitet (aktivitets-API) → interna events för regler (#4).
- Managed/extern Nextcloud-topologi vid större team (SELF-HOST-STACK.md).
