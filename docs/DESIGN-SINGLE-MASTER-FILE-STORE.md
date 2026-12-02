# Design: Single master file store (Nextcloud som enda fillager för användarfiler)

SPDX-License-Identifier: AGPL-3.0-or-later

Status: **designutkast, ingen kod ändrad**. Skrivet 2026-12-01 mot `main` f082d58.
Bygger på kravsammanfattningen i uppdraget (R1-R10 + beslut D1). Originalfilen
`MEMAIX-REQ-single-master-file-store-v0.1-proposal.md` gick inte att läsa via
`memory_read`/`memory_search` (inte en minnesnot, troligen en Nextcloud-fil): kontrollera
designen mot den före bygge. Sökvägar nedan är relativa `gateway/src/memaix_gateway/`
om inget annat anges; `fil:rad` gäller commit f082d58.

Bakgrund: PR #269 ("Ett enda filspår", `FEATURE-NEXTCLOUD-BACKEND.md`) gav `single_file_store` som en **spärr**:
`files_write` nekar och pekar på `nc_files_write`. Detta dokument gör lagret *transparent*: samma namn och argument, gatewayen väljer lager.

## 0. Sammanfattning av designvalen

1. Ett internt gränssnitt `FileStore` med `VaultStore` (dagens kod, oförändrad) och `NcStore`
   (adaptern + hårdare felhantering). En enda **router-funktion** väljer lager per projekt
   *och per sökväg*: exakta state-sökvägar -> valv, allt annat -> Nextcloud, tveksamt -> nekas.
2. **Grind + aktiveringsmarkör**: global `memaix.file_store_routing` (default av) *och* en markör
   `file_store_active: true` per projekt som bara aktiveringsproceduren (9.2) skriver. `access_admin.py:194` har
   sedan #269 redan satt `single_file_store: true` på varje nytt projekt; utan markör skulle en global grind slå på
   routern för alla dem på en gång, utan förkontroll eller indexomställning. Flaggan ensam räcker alltså aldrig.
3. `nc_*` blir **inte** rena alias: för ett oflaggat projekt med `files`-resurs ska `nc_*` fortsatt
   träffa Nextcloud medan `files_*` träffar valvet. För flaggade projekt går `nc_files_*` genom samma
   routerväg som `files_*` (men behåller egna `create_only`-standardvärden).
4. Sökindex från Nextcloud via **ETag-trädpollning** (källa till sanning, 20-30 s intervall,
   1 PROPFIND Depth:0 i vila). Webhook/Activity bara som lock/attribuering, aldrig sanning.
   Källtyp för flaggade projekt blir `file` (samma rankingposition som valvfiler idag).
5. Skrivning: `If-None-Match: *` / `If-Match` direkt på PUT, ingen temp+MOVE vid överskrivning.
   ETag exponeras **additivt** (`files_list`-poster, nytt `files_stat`, valfria `if_match`/`create_only`
   på `files_write`); `files_read` och `files_write` behåller returtypen `str`.

## 1. Nuläge

### 1.1 Lagren och vägen genom koden

| Lager | Verktyg (server.py) | Implementation | Backend |
|---|---|---|---|
| Valv | `files_list/read/write/search` (1947-1971), `files_move/delete` (1977-2010) | `tools/files.py`, `tools/vault_trash.py`, `vault_fs.py` | disk, `acl.resource(p,"vault")` |
| Nextcloud | `nc_files_list/read/write/write_binary/read_binary/search/share_link/move/delete` (2571-2712) | `tools/nc_files.py`, `tools/nc_trash.py` | `WebDavFilesAdapter` (`connectors/adapters/files_webdav.py:258`) via `_get_nc_files` (server.py:2564) och registret (`connectors/registry.py:112`, `catalog.py:123`) |
| Soptunna | `trash_list/restore/purge` (2715-2770) | `trash_store.py` (SQLite, `store`-kolumn `vault`/`nextcloud`), `tools/trash_purge.py`, `tools/vault_purge.py` | båda lagren; `.trash/<stamp>-<id>/<sökväg>` i respektive rot |
| Sök | `search_all` (1325), `search_reindex` (1342), `search_status` | `search/{store,index,query,embedder}.py`, krokar i server.py (388-513, 875-897) | SQLite FTS5 + vektorer i `memaix-index.db` |
| Webb | `/app/api/files*` (`web/api/files.py`, `files_upload.py`) | direkt mot `nc_files`-lagret | Nextcloud |

Varje anrop går `_rl` (server.py:301) -> ACL -> `_audited` (309; loggar ok/fel + `str(exc)`) -> `_maybe_record_timeline` (345),
`_maybe_index_for_search` (875), intern händelse: den enda punkt som ser alla anrop.

### 1.2 Semantikskillnader mellan lagren (det nya FileStore måste normalisera)

| Område | Valv | Nextcloud | Normalisering i designen |
|---|---|---|---|
| Rollkrav | collaborator (`files.py:84,106,125`) | collaborator; `nc_files_download` reader (nc_files.py:54) | oförändrat; ändra inte webbens reader-nedladdning här (se 10.2) |
| `list` på filsökväg | en post (`files.py:89`) | `[]` (PROPFIND på fil, `files_webdav.py:304`) | NcStore returnerar en post som valvet |
| `list` på saknad sökväg | `[]` (`files.py:87`) | `HTTPError` (`:283`+`raise_for_status`) | NcStore: 404 -> `[]` |
| Listpost | `{name,type,size}` | samma, `size:None` för dir | samma + additivt `etag`, `modified` |
| `read` saknad | `FileNotFoundError("not a file: ...")` | `HTTPError` med URL i texten (`:315`) | fast text `not a file` (utan sökväg/URL) |
| `read` avkodning/storlek | strikt UTF-8 (`vault_fs.py:236`), ingen gräns | `resp.text` (löst, gissar kodning), **ingen** gräns (`:312-316`) | strikt UTF-8, tak 5 MiB, annars fast fel som pekar på `nc_files_read_binary` |
| `write` storlek | 1 MiB (`vault_fs.py:65,277`) | **ingen gräns** (`nc_files.py:64`) | `MAX_WRITE_BYTES` gäller även NcStore via `files_write` |
| `write` atomik | `O_TRUNC` rakt in (`vault_fs.py:317`), **inte** atomisk; `O_EXCL` vid skydd | PUT; `If-None-Match: *` vid `create_only` (`:368`) | se 5 |
| Skyddade sökvägar | `is_protected` på alla stavningar (`files.py:114`) | `_must_create` (nc_files.py:26) | samma regel (`nc_trash.py:43-50,89`), en implementation |
| Ägarkrav state | owner för `memory/ backlog/ pm/` + onboarding (`vault_fs.py:144-168`) | finns inte | router skickar state till valv, där regeln gäller som idag |
| Reserverade namn | `.git*`, `.memaix*`, `.trash`, 8.3, root-state (`vault_fs.py:70,112,193`) | bara `.trash` (`files_webdav.py:57,212`) | NcStore behåller sin lilla lista + router-kollision (2.3) |
| Symlänkar | aldrig följda, `O_NOFOLLOW`, dir-fd i vault_trash (`vault_trash.py:111-239`) | finns inte i WebDAV; delningar följer filen | inget att porta; men *namn* från PROPFIND valideras (10.3) |
| Teckenregler | `_clean_parts` (`vault_trash.py:130`), `check` (`vault_fs.py:193`) | `_safe_rel` (`files_webdav.py:188`): backslash, kontrolltecken, `.`/`..`, 1024 tecken, percent-kodar | en gemensam `clean_rel()` ovanpå båda |
| Sökresultat `path` | `a/b.md` (`files.py:172`) | `/a/b.md` (`files_webdav.py:767`) | kanoniskt utan inledande `/` (valvets form) |
| `files_search` omfång | alla textfiler, ingen storleksgräns | hoppar >200 kB (`:32,778`), sväljer lista-/läsfel tyst (`:761-791`), **ingen** mappgräns | tak på antal mappar/filer/tid, fel stoppar (R6); nås taket nekas anropet med fast text (`too_large: narrow the path`), aldrig tyst delresultat |
| Felsträngar | `ValueError`/fasta texter | `requests`-fel bär URL + `memaix-<p>` (list/read/`_put` använder `_request`, inte `_dav`) | alla NcStore-anrop via `_dav`-liknande mappning till fast text (PR 1) |
| Binärt | inget verktyg | `nc_files_write_binary/read_binary`, tak 5 MiB (nc_files.py:23) | oförändrat NC-only, men routerkontroll (2.2) |
| Soptunna | `<vault>/.trash`, dir-fd, `RENAME_NOREPLACE` (`vault_trash.py:274-326`) | `<NC-rot>/.trash`, MOVE `Overwrite: F` + delningar återkallas (`nc_trash.py:186-336`) | `trash_*` är redan lagermedvetna (`vault_trash.py:823`) |
| Statusspärr | `single_file_store` nekar `files_write` (`files.py:42-79`), läsning orörd | - | ersätts av routern när grinden är på (2.2) |
| Mappstruktur | rot = valvet | rot = `files.url`; dokumentationen (AI-CLIENTS.md:418-422) säger `Memaix – <projekt>`, men `provision_project_files` (`nextcloud_provision.py:369-440`) returnerar **kontots rot** och skapar varken mappen eller delningen | PR 8, se 8 |

Övriga fakta som designen bygger på:
- `files_webdav.py:185-188` `_safe_rel` är den enda vägspärren mot NC; `iter_tree/walk_tree` (`:532-564`)
  tar tak 10 000 poster, 64 nivåer, valfritt antal mappar; allt på Depth:1 (inget `infinity`).
- `_propfind` (`:474`) ber bara om `resourcetype` och `getcontentlength`: **ingen ETag, fileid, mtime**.
- Felmodellen: `AdapterError`/`TransportError`/`Unreachable`/`NotFound`/`TargetExists` (`:77-110`),
  `never_sent()` (`:152`) skiljer "aldrig skickat" från "kan ha utförts". Probe-mönstret
  `_probe_move` (`nc_trash.py:250`) och `_uncertain` (`:140`) finns redan för MOVE.
- Sökindex: `index_upsert` (`search/index.py:51`) chunkar 800/120 tecken, bara text. Hookarna väljer
  lager på **verktygsnamn**: `SEARCH_INDEX_HANDLERS` (server.py:507) `files_write`->`file` (ref som klienten
  skrev den), `nc_files_write`->`nc_file`; `SEARCH_REINDEX_HOOKS` (492) för flytt/radering. `nc_files_write_binary`,
  webbuppladdning och `nc_generate_report` indexeras inte. `reindex_project` (`search/index.py:165`) läser **bara**
  valvet och `search_reindex` kan alltså inte återskapa NC-index.
- `search_all`: `_NEED_FOR_SOURCE` file/nc_file = collaborator (`query.py:20`). Per källtyp hämtas träffar
  och **konkateneras** i ordningen memory, file, backlog, nc_file (`:139-159`) innan RRF rankar på position
  (`:64`): källtypens ordning påverkar rankingen. FTS har inget `ORDER BY rank` (`store.py:152`) och
  semantiska kandidater är ett oordnat `LIMIT 500` per källtyp (`store.py:133`, `query.py:217`).
  Decay räknar från `updated_at` = indexeringstid (`store.py:169`), default av.
- Tidslinjen (`timeline/inverse.py:179`) loggar bara `nc_files_move/delete`, `files_move/delete`: **inga skrivningar**.
  `actions` (`timeline/store.py:39`) har varken klient eller bytes och rensas efter retention (`:165`).

## 2. FileStore, router och samexistens

### 2.1 Gränssnitt (ny `file_store.py`, endast intern)

```python
class FileStore(Protocol):
    layer: str                                   # "vault" | "nextcloud"
    def list(self, rel: str) -> list[Entry]: ...           # Entry: name,type,size,etag?,modified?
    def stat(self, rel: str) -> Stat | None: ...           # type,size,etag,modified,fileid?
    def read_text(self, rel: str, *, max_bytes: int) -> ReadResult: ...   # text, etag?
    def write_text(self, rel: str, text: str, *, create_only: bool, if_match: str | None) -> WriteResult: ...
    def move(self, src: str, dst: str, *, overwrite: bool) -> MoveResult: ...
    def trash(self, rel: str, *, reason: str, recursive: bool, expected_count: int | None) -> TrashResult: ...
    def search(self, query: str, rel: str, *, limits: SearchLimits) -> SearchResult: ...
    def restore(self, record: dict, to_rel: str | None) -> RestoreResult: ...
```

Felmodell: `FileStoreError(code, message)` med fast `message` (aldrig sökväg-i-fri-text, URL, konto,
innehåll). Koder: `not_found`, `exists`, `conflict` (If-Match), `protected`, `reserved`, `too_large`,
`not_text`, `unavailable` (transport/5xx/429 efter retry), `uncertain` (utfall okänt), `invalid_path`,
`frozen`. Verktygslagret mappar till dagens `ValueError`/`AccessDenied` så **feltexterna för befintliga
fall förblir desamma** (testas, 3.3). Den exakta sökvägen (R6 "hårda fel med exakt sökväg") läggs av
tool-lagret från *klientens egen* indata i en separat fast fras (`unavailable: <path>`); sökvägen kommer
aldrig från serversvar.

`VaultStore` = tunna omslag runt `tools/files.py`/`vault_trash.py`/`vault_fs.py` (ingen logikändring).
`NcStore` = `WebDavFilesAdapter` + `tools/nc_trash.py`-logiken bakom samma gränssnitt; `nc_trash.py`s
delningsåterkallelse, probe och pending/aktiv-poster återanvänds oförändrade.

### 2.2 Valet av lager: en funktion, alla vägar

```python
def route(acl, project, rel_parts, *, op) -> Route:    # Route(layer, rel, reason)
```

Regler i ordning (första träff gäller; allt oklart nekas):

1. `mode = file_store_mode(acl, project)` ersätter `single_file_store()` (`files.py:42`):
   `"nextcloud"` bara om grinden `memaix.file_store_routing` är **true** *och* `single_file_store` *och*
   `file_store_active` är riktiga YAML-booleans `true` *och* `files`-resurs finns. Ickebool -> fel som idag
   (`files.py:55`); grindens värde valideras likadant. `mode == "vault"` -> allt valv (dagens beteende, och
   `_guard_single_store` gäller som idag för flaggade men ej aktiva projekt).
   `file_store_freeze: true` är **oberoende av läget**: skrivning/flytt/radering/restore nekas med fast text,
   läsning går mot det lager läget pekar på (aldrig tyst till valvet, även vid rollback, 9.4).
2. Rensa sökvägen med **en** `clean_rel()` (union av `_clean_parts` + `_safe_rel`: inga `.`/`..`/tomma,
   backslash, kontrolltecken, NUL, 1024 tecken, NFC-jämförelse). Fel -> `invalid_path`.
3. **Exakt** state (`files.py:58-64`: första komponent `memory|backlog|pm` exakt gemener och minst två nivåer,
   eller exakt `shared/onboarding-interview.md`) och `shared/om-*.md` (`vault_fs.is_profile`) -> **valv**
   (skrivregler som idag: owner för state, profilfiler nekas).
4. **Look-alikes** (`vault_fs.is_owner_write_only` slår till men inget exakt state: `Memory/x`, `MEMORY~1`,
   NFC/NFD-former, 8.3) och rotnamn i `RESERVED_ROOT` (`vault_fs.py:70`) -> **nekas** (`reserved`), skickas aldrig
   till NC. Det är samma över-blockering som vault_trash redan gör (`vault_trash.py:143-152`).
5. Allt övrigt -> **Nextcloud**.

Routern anropas av *varje* operation (list, stat, read, write, move båda ändar, delete, restore, search, undo, indexkrokar, migrering,
`files_upload`, `nc_generate_report`). Flytt mellan lager nekas (`moved across stores is not supported`). Samma funktion körs i
VaultStore-skrivningen *inuti* `vault_lock` så att en omkoppling mitt i ett anrop fångas (9.2 steg 6, 9.3).

### 2.3 Samexistens: vad syns var

- **`files_list("/")`** (flaggat projekt): bara NC:s rotinnehåll (utan `.trash`, `files_webdav.py:308`).
  Poster vars namn kolliderar med state-/rotnamn (fold, `vault_fs._fold`) döljs i listan eftersom routern
  ändå skuggar dem. State nås som idag via `memory_*/backlog_*/pm_*`; en *uttrycklig* `files_list("memory")`,
  `files_read("memory/x.md")` fortsätter fungera mot valvet (ingen klient går sönder), men visas inte i rotlistan.
- **`files_list("/sub")`**: bara NC. **`files_read`**: lager efter route.
- **`files_search(q, "/")`** (flaggat): söker **bara NC-trädet**. `memory/` och `backlog/` ingår inte längre
  (tidigare täckte valvssökningen hela valvet). Det är en medveten ändring: de nås via `search_all`
  (källtyperna `memory`, `backlog`). Dokumenteras i verktygsbeskrivningen och i AI-CLIENTS.md.
  `files_search("memory")` uttryckligen -> valv.
- **`search_all`**: oförändrad yta; innehåll i NC indexeras som `file` (4.5). Inga dubbletter: se 4.5.
- **Mänskligt skapad `memory/`/`backlog/`/`pm/`-mapp i NC** (möjlig idag via `nc_files_write("memory/x")`):
  skuggas av routern (osynlig via `files_*`/`nc_*`), syns i Nextclouds webb. Migreringens förkontroll
  (9.2) listar dem och kräver ett beslut (byt namn i NC). Aldrig tyst sammanslagning.
- **Gamla `store=vault`-poster i soptunnan** för flaggat projekt: policy i 3.1 (rad `trash_restore`).

## 3. Verktygen: ny väg och kompatibilitet

### 3.1 Tabell

"Flaggat" = `file_store_mode == "nextcloud"`. Oflaggat projekt: alla rader oförändrade (valv resp. NC).

| Verktyg | Nuvarande väg | Ny väg (flaggat) | Argument | Bakåtkompatibilitet |
|---|---|---|---|---|
| `files_list` | valv | route -> NcStore/VaultStore (rot = NC) | oförändrade | svaret får additiva `etag`,`modified`; ordning som idag |
| `files_read` | valv | route; NC strikt UTF-8, tak 5 MiB | oförändrade | returnerar fortsatt `str` (se 3.3) |
| `files_write` | valv (nekad för flaggat, `files.py:67`) | route; NC: PUT, `MAX_WRITE_BYTES`, protected/`create_only` | **nya valfria** `create_only=False`, `if_match=None` sist || `files_write` | valv (nekad för flaggat, `files.py:67`) | route; NC: PUT, `MAX_WRITE_BYTES`, protected/`create_only` | **nya valfria** `create_only=False`, `if_match=None` sist | gammal anropare ser inget nytt; tidigare felet "use nc_files_write" försvinner (nu ok) |
| `files_search` | valv, alla textfiler | NcStore-sökning med tak (rot) / valv (state-väg) | oförändrade | träffar utan inledande `/`; `memory/backlog` ingår ej (2.3) |
| `files_move` | valv | route båda ändar, samma lager | oförändrade | svar `{moved,from,to,kind,protected,replaced_trash_id}` som idag; NC-fältet `shares`/`references` tillkommer bara för NC |
| `files_delete` | valv | route -> NC `.trash` + delningsåterkallelse | oförändrade | samma torrkörning (`deleted:false` + `needs`) |
| `trash_list` | båda lagren | oförändrad | - | - |
| `trash_restore` | per post (`vault_trash.py:823`) | `store=nextcloud` som idag; `store=vault` för *användarsökväg* i flaggat projekt: **nekas** med text som pekar på att filen ska återställas via `to_path` till NC (alternativ: PR 5 kan kopiera valv->NC; beslut 12.1) | oförändrade | state-poster (kan inte finnas: state raderas inte) |
| `trash_purge` | per post | oförändrad (`trash_purge.py`) | - | - |
| `search_all` | index | index + dublettskydd (4.5) | oförändrade | `source_type` `file` för flaggade projekt |
| `search_reindex` | valv | aktivt: NC-synk med sidindelning (4.3) | oförändrade | svaret får additivt `partial`,`next` |
| `nc_files_list/read/search/write/move/delete` | NC | **flaggat**: samma funktioner som `files_*` med `nc_*`:s egna standardvärden (`nc_files_write.create_only=False`) | oförändrade; `nc_files_write` får additivt, valfritt `if_match=None` sist (nekas när grinden är av) | oflaggat: som idag (NC direkt) |
| `nc_files_write_binary`, `nc_files_read_binary`, `nc_share_link`, `nc_generate_report` | NC | NC, men med routerkontroll (nekar state-sökväg) och policy-hook | oförändrade | `create_only=True`-standard kvar |
| `nc_files_upload` (webb/service-klient, `files_upload.py`) | NC | NC + routerkontroll + hook | - | - |
| `files_stat` (**ny**) | - | route; `{type,size,etag,modified}` | `project,path` | additiv; service-klienter måste ha verktyget tillåtet (default deny, server.py:962) |
| `file_store_report` (**ny**, 7) | - | rapport per projekt | `project` | additiv |

### 3.2 Ingen befintlig klient går sönder, så här bevisas det

- **Argument**: inga befintliga parametrar byter namn, typ eller position; nya är valfria och sist.
- **Returtyper**: `files_read`/`files_write` returnerar `str` (server.py:1953-1967). FastMCP i `mcp>=1.27,<2`
  (`pyproject.toml:18`) härleder utdata-schema från returannotationen (obekräftat i denna miljö: `mcp`
  är inte installerat i systempython; bygget ska verifiera mot låst version). Byts `str` mot `dict` ändras
  schemat för alla klienter. Därför: **ETag och `cached` bärs bara av dict-svar** (`files_list`-poster,
  `files_stat`, `file_store_report`); `files_read`/`files_write` rörs inte. Beslut för Jimmy (12.1).
- **Felsträngar**: kontraktstest (3.3) låser dagens feltexter per verktyg och lager.
- **Alias-semantik**: `nc_*` kan inte bli rena alias (`files_*` är valvet för oaktiva projekt); aliasen är en *gren* i verktygsfunktionen.
- **Service-klienter** (`server.py:945-970`): tillåtelselistan gäller anropat *namn*; routern ger inget extra. **Webben**
  (`web/api/files*.py`) pratar redan med NC och påverkas inte.

### 3.3 Kontraktstest

En parametriserad testsvit kör samma förväntningar mot `VaultStore` och `NcStore` (fejkad NC, 11.2):
list av fil/saknad/rot, read av binär/stor/saknad, write skyddad/ny/befintlig/`create_only`,
move/delete-torrkörning, sökträffsformat, exakta feltexter. Skillnader i 1.2 som inte normaliseras (NC saknar symlänkar) är uttryckliga undantag. Sviten är bevisbördan för "inget går sönder".

## 4. Sökindexet från Nextcloud (R3)

### 4.1 Vad som indexeras och hur (för att behålla rankingen)

- Samma maskineri: `chunk_text` 800/120, `index_upsert`, samma FTS5-/vektortabeller, samma RRF.
- Bara text: ändelse i tillåtelselista (som `REF_TEXT_SUFFIXES`, `nc_trash.py:66`: md, txt, json, yaml, csv,
  html, xml, org, rst, tex) och storlek <= 1 MiB (= `MAX_WRITE_BYTES`, så det som kan skrivas kan indexeras);
  strikt UTF-8, annars hoppas filen över och räknas i rapporten (`skipped_binary`, `skipped_large`).
- `source_type` = `file` för flaggade projekt (rekommendation, beslut 12.1). Skäl: ordningen i
  `_lexical_hits`/`_semantic_hits` (`query.py:139-159`) lägger `file` före `backlog` och `nc_file` sist;
  `nc_file` skulle alltså rangordnas lägre än samma filer i valvet. `nc_file` kvar för oflaggade projekt.
- `ref` kanonisk: `_ref_bare` (`server.py:416`) + NFC, **utan** inledande `/`. Idag lagras ref i klientens
  stavning (`_index_files_write` 388, `_index_nc_files_write` 395), vilket ger dubbletter för `/a` och `a`,
  NFC och NFD. Index-upsert kanoniserar; `files_read(ref)` tar emot båda formerna.
- **"Samma ranking" betyder samma algoritm, inte identiska träffar.** Ett index över hela NC-trädet ändrar
  kandidatmängden: FTS saknar `ORDER BY rank` och semantiska kandidater är ett oordnat `LIMIT 500` per
  källtyp (se 1.2). I ett stort projekt kan relevanta chunkar falla utanför de 500. Det är en befintlig
  svaghet som syns tydligare med fler filer; att rätta den (ORDER BY rank, förfiltrering) är utanför detta
  uppdrag men förs som risk (12.2). Decay (`decay_lambda`, default 0) räknar från indexeringstid: synken
  sparar filens `modified` som `updated_at` (nytt valfritt argument i `replace_chunks`) så en omindexering
  inte "föryngrar" allt.

### 4.2 Alternativ för att upptäcka förändringar

| Alternativ | Hur | För | Mot | Roll |
|---|---|---|---|---|
| **ETag-trädpollning** | `PROPFIND Depth:0` på roten (`getetag`); ändrad -> `Depth:1` bara på mappar vars ETag ändrats; jämför barn mot lagrat träd | Ingen serverkonfiguration, upptäcker även människors ändringar, flytt via `oc:fileid`, borttagning via saknad post, fungerar med Depth:infinity avstängt | Latens = pollintervall; vem som ändrade framgår inte | **Källa till sanning** |
| Webhook (`webhook_listeners`) | NC anropar gatewayen vid `NodeCreated/Written/Deleted/Renamed` | Snabbt | Ny publik endpoint (autentisering med hemlighet/HMAC, rate limit), leverans via bakgrundsjobb (kan fördröjas till cron-intervall), ingen garanti; app + registrering kräver NC-admin | Valfri **ringklocka** som bara väcker pollern; nyttolasten ignoreras |
| Activity API (`/ocs/v2.php/apps/activity/api/v2/activity/files?since=<id>`) | Cursor-baserad lista med händelse, användare, objekt | Billig, **säger vem** (människa vs projektkontot) -> R8 | Kan vara avstängd/aggregera, retention, beror på app-inställningar; inte fullständig nog som sanning | **Attribuering** och tidslinje, ej sanning |
| `REPORT sync-collection` | WebDAV-synk-token | Skulle vara effektivast | Min bedömning: stöds för CalDAV/CardDAV, **inte** för fil-samlingen (`remote.php/dav/files`). Verifiera på NC 32 (Wash) | Förkastas om obekräftat |
| `SEARCH` (DASL `basicsearch`, `getlastmodified > T`) | En fråga över hela trädet | Hittar nya/ändrade utan trädvandring | Hittar inte raderingar eller flyttar (mtime oförändrad) | Möjlig komplettering för kallstart |
| `PROPFIND Depth:infinity` | - | - | Ofta avstängd, kan inte tak-sättas, hotar minne | **Används inte** |

Verifieras på NC 32 av Wash innan PR 6: att mappars ETag propagerar uppåt till roten vid ändring djupt
ner (bas för hela pollern), att `oc:fileid` överlever MOVE, att `PUT` över befintlig fil behåller `fileid`.

### 4.3 Pollern (rekommenderad)

Ny `search/nc_sync.py`, drivs av en bakgrundsloop i `server_http._BACKGROUND_LOOPS` (server_http.py:739;
ny post `("file_store", "sync_enabled", _file_store_sync_loop)`), ett jobb per flaggat projekt, trådpool (`to_thread`).

Tabeller i `memaix-index.db` (**schemaändring, kräver Jimmys ja, 12.1**):
`nc_tree(project, path, fileid, etag, is_dir, size, modified, indexed_etag, first_seen_dirty, status)`,
`nc_sync_state(project, root_etag, last_ok, last_full, consecutive_failures, paused_reason)`.

Algoritm per tick (var 20-30 s, med jitter):
1. `PROPFIND Depth:0` rot -> `getetag`. Lika med `root_etag` -> `last_ok=now`, klart (1 anrop/tick i vila,
   ~3 000/dygn/projekt, försumbart).
2. Annars DFS: för varje mapp med ändrad/ny ETag `PROPFIND Depth:1` (nya egenskaper: `getetag`, `oc:fileid`,
   `getlastmodified`, plus befintliga); jämför barn mot `nc_tree`: ny/ändrad ETag -> indexjobb; saknad ->
   borttagen; samma `fileid` på ny sökväg -> flytt (byt ref i indexet utan omembedding om ETag lika, annars omindexera);
   nedstigning bara i mappar vars ETag ändrats. Kostnad: djup + bredd längs ändrade grenar, aldrig hela trädet.
3. Budget per tick (t.ex. 200 mappar, 25 s); överskott ligger kvar som `dirty` till nästa tick (ingen 10 000-gräns som
   kastar fel: `walk_tree`s `TreeTooLarge` används **inte** här, trädet vandras inkrementellt med sparad markör).
4. `root_etag` skrivs först när hela diffen klarats; annars körs den om (idempotent).
5. Indexjobb: GET (tak, strikt UTF-8, ändelselista) -> `index_upsert`/`index_delete`; embeddningar ratebegränsas
   (N filer/s) så en första fullindexering av stort träd inte svälter gatewayen.
6. Gatewayens egna skrivningar indexeras synkront som idag och uppdaterar `nc_tree` med den ETag PUT-svaret
   gav (`OC-ETag`/`ETag`), så pollern inte gör om dem.
7. Filnamn och mappnamn från PROPFIND är **otrodd text**: varje namn valideras med `clean_rel()`/`_safe_rel`
   innan det blir `ref`/DB-rad/loggrad; ogiltiga namn hoppas över och räknas (`skipped_invalid`).
8. Fel: 401/403 -> pausa projektet (`paused_reason=auth`, larm, inga fler försök förrän manuellt/`reload`) så
   Nextclouds brute-force-skydd inte låser kontot/IP:t; 5xx/429/timeout -> exponentiell backoff (30 s -> 10 min),
   `consecutive_failures` styr larm (6.4). Ett trasigt dokument stoppar aldrig övriga (kö med felräknare per fil).

Fördröjning mäts som `index_lag_s = now - min(first_seen_dirty)` över väntande poster, plus
`last_ok_age_s`. Mål: < 60 s (poll 20-30 s + indexjobb). Visas i rapporten (7.2) och larmar vid > 5 min.

Omindexering: `search_reindex(project)` (owner) för flaggat projekt = nollställ `nc_tree.indexed_etag` och kör
synk med sidindelning (`search_reindex` returnerar dict, så `{partial,next}` går additivt); manuell, inte automatisk.

### 4.4 Webhook och Activity (senare, valfria)

- Webhook: publik route med hemlig header (konstant tid), rate limit, **ignorerar nyttolasten** och sätter bara `wake` på
  projektets pollkö; riktig autentisering, aldrig bara IP. Bygg inte förrän pollern visat sig för långsam.
- Activity: bakgrundsloop läser `since=<sista id>` per projekt, skriver `file_events` (7.1) med `source=human`
  när aktören är en annan NC-användare än `memaix-<projekt>`. Aktörsnamnet lagras som given text, aldrig tolkad.

### 4.5 Dubblettskydd och omställning av indexet

Mekanismer (alla behövs, fail closed):
1. `reindex_project` för flaggat projekt hoppar över `_index_other_files` (`search/index.py:146`); memory/backlog-pass oförändrade.
2. Vid aktivering rensas **både** `file`- och `nc_file`-rader för projektet och NC-synk köar full indexering
   (`store.refs()` + `delete`; ingen schemaändring).
3. Frågetid: `search_all` släpper `nc_file`-träffar för *aktiva* projekt (gamla rader kan inte läcka) och
   `file`-träffar vars ref är state/reserverad som idag (`query.py:127-136`).
4. Indexkrokarna (`_index_files_write`, `_index_nc_files_write`, `_reindex_*`, server.py:388-513) väljer källtyp
   och lager via routern, inte via verktygsnamn; `nc_files_write` på flaggat projekt ger `file`.
5. Att migreringen aldrig raderar valvkopiorna (`files_migrate.py:14`) är därför ofarligt för indexet.

## 5. Optimistisk samtidighet och atomisk skrivning mot Nextcloud (R5)

| Fall | Mekanism | Utfall |
|---|---|---|
| Ny fil, får inte finnas (`create_only`, skyddad sökväg utan `protected`) | `PUT` + `If-None-Match: *` (finns, `files_webdav.py:368`) | 412 -> `exists` ("already exists" / `PROTECTED_OVERWRITE_MSG`) |
| Överskriv med bevakning | `PUT` + `If-Match: "<etag>"` från `if_match` | 412 -> `conflict`: "filen har ändrats sedan du läste den; hämta om" (ingen innehållsläcka) |
| Överskriv utan bevakning (som idag) | `PUT` | sist skriver vinner, men NC:s versionshistorik bevarar det gamla (5.3) |
| Saknad mapp | PUT; 404/409 -> MKCOL-kedja -> PUT igen (finns, `:371-374`) | oförändrat |
| Flytt, radering | MOVE `Overwrite: F`, flytt till `.trash` (finns) | oförändrat; `nc_trash` pending/aktiv-poster |

5.1 **Ingen temp-fil + MOVE vid överskrivning.** Ett MOVE-över-befintlig byter filobjekt: risk att `fileid`,
delningar och versionshistorik förloras, och `Overwrite: T` finns inte i adaptern (medvetet `F`). PUT mot
befintlig fil behåller dem (Wash verifierar på NC 32: `fileid` lika före/efter, delning kvar, ny version skapas).
Nextcloud skriver själv via serversidig delfil och byter namn vid klar skrivning (obekräftat på vår instans;
Wash avbryter en stor PUT och kontrollerar att ingen halv fil blir synlig). För *nya* filer behövs ingen egen temp.

5.2 **ETag i svar utan att bryta argument**: se 3.2. `files_list` ger `etag` per post; `files_stat` ger en post;
`files_write(if_match=...)`. PUT-svarets `ETag`/`OC-ETag` returneras av `NcStore.write_text` internt (`WriteResult.etag`)
och används för `nc_tree` och rapport; en klient som vill ha den nya ETag anropar `files_stat`. ETag-strängen behandlas
som ogenomskinlig, citattecken bevaras, och jämförs aldrig av gatewayen (servern avgör, 412).

5.3 **Versionshistorik och papperskorg (krav)**: `files_versions` ska vara på; gatewayen kan inte slå på det per konto
(`FEATURE-NEXTCLOUD-BACKEND.md` "Ej gjort"). Hälsoprovet (6.4) kontrollerar att versions-DAV svarar efter en provskrivning
och larmar annars. Radering = flytt till projektets `.trash` i 14 dagar (finns); `trash_auto_purge` förblir **av** per
projekt (default); endast `trash_purge` med mänskligt godkännande, eller den valfria autorensningen, gör riktig `DELETE`,
varvid NC:s egen papperskorg (`files_trashbin`) kan hålla en kopia (`files_webdav.py:659`).
Notera: `.trash` och versioner räknas mot kontots kvot (2 GB, `nextcloud_provision.py:34`); rapporten visar kvot (7.2).

5.4 **Lås**: servern avgör skrivkonflikter, så ingen per-sökväg-lås på ren skrivning. En **per-projekt-lås** (i
processen, som `vault_lock`, `vault_fs.py:291`) serialiserar de sekvenser vi själva består av: `move`+`overwrite`
(flytta gammalt mål till `.trash`, sedan MOVE), `delete`, `restore`. Det räcker eftersom gatewayen är en process
(samma antagande som `vault_fs.py:291`); risken att en människa ändrar mitt i täcks av `Overwrite: F`/412.

5.5 **Människors parallella ändringar**: en människa som sparar i NC:s webb mitt i en gateway-skrivning ger 412 (med `if_match`)
eller sist-skriver-vinner med versionshistorik. `if_match` görs inte obligatoriskt (skulle bryta "oförändrade argument");
verktygsbeskrivningen rekommenderar `files_stat` -> `files_write(if_match)` för delade filer.

## 6. Felbeteende, retry, cache, hälsoprov och larm (R6)

### 6.1 Retry/backoff per metod (ny `connectors/adapters/dav_retry.py`, används av alla NcStore-anrop)

| Metod | Idempotent? | Retry | Vid tvetydigt utfall |
|---|---|---|---|
| `GET`, `PROPFIND`, OCS `GET` | ja | upp till 3 försök: backoff 0,25/0,5/1 s + jitter; på anslutningsfel, timeout, 502/503/504, 429 (läs `Retry-After`, tak 5 s) | - |
| `MKCOL` | ja (405 = finns) | som GET (`_mkcol` har redan 423-retry, `:345`) | - |
| `PUT create_only` | nej | bara om `never_sent()` (`:152`) eller 429/503 | **probe**: `GET` + sha256; lika -> `ok`, annat -> `exists`, kan ej avgöras -> `uncertain` |
| `PUT` överskriv | nej (kan skriva över annans) | bara `never_sent()`/429/503 | probe som ovan; `uncertain` om GET misslyckas |
| `MOVE` | nej | bara `never_sent()`; 423-retry finns (`:583`) | **befintligt** `_probe_move`/`_settle_failed_move` (`nc_trash.py:250,471`) |
| `DELETE` (purge) | nej | aldrig | befintligt `_delete_may_have_happened` (`trash_purge.py:247`) |
| OCS `DELETE` share | ja (404 = klart) | som GET | - |

Alla försök under ett **totaltak** per verktygsanrop (20 s), så MCP-klientens timeout inte slår först. Efter
N följande fel per projekt (5) öppnas en **brytare** i 30 s: anrop felar direkt med "lagringen är nere sedan hh:mm"
i stället för att alla väntar ut timeouten. 4xx (utom 429, 423) retryas aldrig.

### 6.2 Ingen tyst reserv till valvet

När NC inte svarar får ett flaggat projekt **hårda fel** med klientens egen sökväg:
`unavailable: <path>: the file store did not answer; nothing was changed (writes) / try again`. Aldrig
läsning/skrivning mot en gammal valvkopia. `uncertain` är ett eget, tydligt fel (som MOVE idag). State
(`memory_*`, `backlog_*`, `pm_*`, onboarding) ligger i valvet och påverkas inte av ett NC-avbrott.

### 6.3 Read-through-cache (kort, markerad)

- Var: i `NcStore`, per `(project, kanonisk sökväg)`, process-lokalt LRU (max 200 poster / 20 MiB), ingen disk.
- `files_list`/`files_stat`: TTL 10 s; varje post bär additivt `"cached": true, "age_s": n` när den kom från cachen
  (listorna är `list`, så fälten sitter per post, inte överst).
  Skrivning/flytt/radering via gatewayen invaliderar berörd post och föräldramappen direkt.
- `files_read`: returnerar `str`, kan alltså **inte** bära en markering. Därför valideras läsningar mot servern:
  villkorlig `GET` med `If-None-Match: <etag>` (304 -> cachad text, aldrig inaktuell). Vid NC-avbrott: hårt fel (6.2),
  aldrig stale-svar. Vill Jimmy ha stale-läsning vid avbrott krävs ett nytt dict-verktyg (beslut 12.1).
- Cachenyckel är normaliserad (NFC, kanonisk), per projekt, ACL kontrolleras **före** cachen (en cachad post kringgår aldrig ACL).

### 6.4 Hälsoprov och larm

Det befintliga väktarjobbet körs var 6:e timme (`ops/memaix-watchdog.timer`) och kan inte ge "5 minuter".
Ny bakgrundsloop `file_store_health` i `_BACKGROUND_LOOPS` (server_http.py:739), per flaggat projekt var 60 s:
1. `PROPFIND Depth:0` på roten (+ kvotegenskaper `quota-used-bytes`/`quota-available-bytes`).
2. Var 15:e minut en liten provskrivning/läsning/radering av en dold probfil i `.trash/_probe` (nytt adaptergränssnitt
   med `allow_trash`, aldrig i användarträdet) och kontroll att versions-DAV svarar.
3. Tillstånd i `nc_sync_state`/liten tabell `file_store_health(project, down_since, last_ok, alerted_at)`.
4. **Larm** när `now - down_since >= 5 min`: ett meddelande till Jimmy via befintliga kanaler
   (`notify/channels.py` `EmailChannel`/`WebhookChannel`, konfig `memaix.file_store.alert_*` på samma sätt som
   `booking.watch_to`, server_http.py:~700). Innehåll: projektnamn, sedan när, felklass (`timeout`/`http 5xx`/`401`),
   aldrig URL, kontonamn, sökväg eller hemlighet. Upprepas var 6:e timme, plus "återställd". 401/403 larmas som
   `auth` direkt (pausar pollern, 4.3).
5. Ligger gatewayen själv nere larmar inte loopen: det är väktarens uppgift (6 h) eller en extern provare mot NC. Kvarvarande lucka.

## 7. Tidslinje och rapport (R8)

### 7.1 Händelser

Nytt `file_events`-lager (SQLite, ny tabell i data-katalogen; **schemaändring, 12.1**):
`(id, ts, project, user, client_id, tool, op, path, to_path, bytes, etag, source, ok)`.
- `op`: `write|create|move|delete|restore|purge`; `source`: `gateway|human` (human via Activity, 4.4).
- Fylls i `_audited` (server.py:309) via ny `FILE_EVENT_HANDLERS`-karta (samma mönster som `TOOL_HANDLERS`,
  `timeline/inverse.py:179`), för **både** `files_*` och `nc_*` och `trash_restore/purge`. `client_id` från
  `_caller_client_id()` (server.py:582, tas ur verifierad token, aldrig argument). Bytes = längden på det som
  skrevs (aldrig innehåll). Misslyckade/nekade anrop loggas med `ok=0` (audit finns redan, men utan klient).
- **Tidslinjen** (`actions`): skrivningar får en post "Skrev <sökväg> (<n> byte)" utan inverse (`_no_inverse`,
  `inverse.py:171`) via den vanliga `TOOL_HANDLERS`; klient och bytes i summary-texten, så **ingen kolumnändring
  i `actions`** behövs. (Alternativ: nya kolumner, beslut 12.1.) Flytt/radering loggas redan; ångra går via routern (3.2/9).
- Retention: `file_events` 400 dagar (egen purge); `actions` har egen (`store.py:165`).

### 7.2 `file_store_report(project)` (nytt verktyg, collaborator)

**Ersatt i PR 7:** `file_store_health(project)` (owner, read-only, inga Nextcloud-anrop) ersätter `file_store_report` (collaborator) för hälsa, kvot och synkläge; `files`/`bytes`/`last_write`-delarna är inte byggda. Activity-flödet (`source=human`, 4.4) väntar: pollningen ger redan `source=external`, och flödet måste filtrera bort provfilen.

Returnerar `{layer, flag, gate, files, bytes, last_write, last_write_by, last_sync_ok_age_s, index_lag_s, storage_up,
quota_used, quota_total, trash_entries, skipped:{binary,large,invalid}, errors_24h}`. `files`/`bytes` ur `nc_tree` (ingen NC-vandring),
kvot ur hälsoprovet. Läser bara; sökvägar ur serversvar returneras bara validerade. Läggs i `capabilities/catalog.py:224-243` och manualen.

## 8. Projektskapande och rättigheter (R4)

Idag (`access_admin.py:139-202`): `create_project` skapar valvet, och om `nextcloud_provision` är konfigurerat
(`nextcloud_provision.py:369-440`) ett **eget NC-konto** `memaix-<projekt>` (kvot 2 GB, lösenord i `secrets/nc-<projekt>`,
`password_ref: file:`), sätter `files:`-resursen och `single_file_store: true`. Kontot är redan minsta rättighet i den
meningen att det bara äger sitt eget träd; gatewayen upprätthåller ACL, inte NC.

Saknas (PR 8):
1. **Mappen `Memaix – <projekt>`**: skapa via MKCOL som projektkontot och sätt `files.url` till mappen (adaptern klarar
   det, `_ocs_context`, `files_webdav.py:419-432`; `_normalise_base` hanterar tankstreck/åäö). Idag pekar `url` på kontots rot.
2. **Delning till ägaren** (OCS `shareType=0`) så mappen syns i ägarens Nextcloud-app (AI-CLIENTS.md:418-422 lovar det).
3. **Mappning Memaix-användare -> NC-användare** finns inte i `acl.yaml`; nytt valfritt fält `users.<id>.nextcloud_user`
   (strikt sträng, valideras mot `_NAME`-liknande regel). Utan fält delas inget (fail closed).
4. **Roller -> NC-rättigheter** (OCS-bitmask: 1 läs, 2 ändra, 4 skapa, 8 radera, 16 dela):
   `reader`=1, `collaborator`=15, `owner`=31. Rollbyte i `set_member` (`access_admin.py:233`) synkar delningen.
   **Gatewayen är fortfarande ACL-auktoriteten** för MCP/webb; NC-delningen styr bara vad en människa kan göra direkt i NC.
   Drift (delning utan motsvarande roll) rapporteras, rättas inte automatiskt.
5. **`.trash` i den delade mappen** är synlig/raderbar för människor med skrivrätt i NC (idag likadant). Alternativ: lägg
   `.trash` utanför den delade mappen (kontots rot) och synka-roten i undermapp. Beslut 12.1 (påverkar `_trash_rel`, `files_webdav.py:616`).
6. Rollback vid fel finns (`_rollback_project`, `:204`): utvidgas till mapp/delning; kontot tas bort manuellt som idag.
7. `single_file_store: true` sätts redan (`:194`); med grinden av händer inget nytt (R10: 9.1).

## 9. Flaggan, migreringen och omkopplingen (R10)

### 9.1 Semantik

- `single_file_store: true|false` per projekt (strikt boolean, `files.py:42-55`; nya projekt `true`, finns) betyder "får
  inte ha användarfiler i valvet". Det är **aktiveringsmarkören** `file_store_active: true` som slår på routern, och bara
  `file_store_switch` (nedan) skriver den. Nya projekt: `file_store_active: true` sätts av `create_project` (tomt valv, inget att migrera).
  Befintliga flaggade projekt har ingen markör och förblir i dagens läge tills de aktiveras. Reversibel (9.4).
  Valfri `file_store_freeze: true` (boolean) för frysfönster.
- **Effektivt läge** = grind AND flagga AND markör AND `files`-resurs. Grinden i `memaix.yaml`, default **false**, gör att PR 1-5 deployas utan effekt.
- **Frysning, aktivering och rollback är en admin-åtgärd inuti gatewayen** (ny auditerad admin-väg/verktyg `file_store_switch(project,
  action)`, owner+admin, MFA-skyddad webb-adminroute som övriga admin_write): den skriver `acl.yaml` via `AclWriter`
  (`web/acl_writer.py:61,70`), håller `vault_lock` och anropar `server.reload_acl()` (`server.py:169`, kravet i `access_admin.py:10`) i
  *samma process*. `reload_acl` och `vault_lock` når inte en annan process, så ett fristående skript kan inte göra detta;
  `scripts/migrate_vault_files_to_nextcloud.py` kopierar och jämför bara.

### 9.2 Migreringsväg (per projekt)

1. **Förkontroll** (skrivskyddad): `files_migrate.migrate(apply=False)` (`files_migrate.py:53`) + ny kollisionsrevision:
   NC-rotnamn som skuggas av routern (2.3), valvets användarfiler, `store=vault`-poster i soptunnan, hälsoprov grönt,
   versions-DAV ok, kvot räcker. Allt oklart stoppar.
2. **Backup**: git-commit av valvet (`gitvault`) + tarball; `migrate`-manifestet (sökväg + sha256) sparas. Migreringen raderar
   aldrig något (`files_migrate.py:14`).
3. **Frysfönster**: `file_store_switch(freeze)` (in-process, 9.1): skrivning/flytt/radering nekas med fast text; läsning mot valvet
   (läget är ännu `vault`).
4. **Kopiera**: `migrate(apply=True)`: `create_only` PUT, läser tillbaka, jämför sha256, `conflict` rörs inte, filer >50 MiB
   rapporteras `too_large` (`:28`). Körs om tills bara `migrated`/`already` återstår.
5. **Kontroll 100 %**: ny jämförelse läser *båda* sidor och jämför mängd, antal och sha256 per fil (inte bara det som just
   skrevs); resultatet sparas som rapport. Utan 100 % ingen omkoppling.
6. **Aktivering (atomär per projekt)**: `file_store_switch(activate)` i gatewayprocessen, medan `vault_lock(<valv>)` hålls
   (`vault_fs.py:291`): rensa `file`/`nc_file`-index (4.5) och köa full NC-synk, sätt `single_file_store` + `file_store_active: true`
   och ta bort frysflaggan i **en** `AclWriter.update`, kör `reload_acl()`.
   VaultStore-skrivningar läser läget igen *inuti* sitt eget `vault_lock` (routern 2.2 punkt 1); ett anrop som redan passerat
   routern med gammalt läge får därför vänta på låset och ser det nya läget. NcStore-skrivningar kontrollerar likadant vid rollback.
   Pågående anrop vilar på den `acl`-ögonblicksbild de fick (`_get_acl()`), ny ögonblicksbild efter `reload_acl()`.
7. **Efterkontroll**: `files_list`, läs/skriv/flytta/radera-rök mot projektet (Wash), indexfördröjning < 60 s, rapport grön.
8. Valvkopiorna ligger kvar; deras borttagning är ett separat mänskligt beslut efter en karenstid.

### 9.3 Skrivning i fel lager under övergången

Fyra skydd: (a) frysflaggan stänger alla skrivvägar före kopieringen; (b) omkopplingen sker under valvlåset;
(c) routern körs på *varje* väg, inklusive `_undo_files_move`/`_undo_nc_files_move`/`_undo_trash_restore`
(server.py:544-570, som idag anropar lagren direkt), indexkrokar, `files_upload.py`, `nc_generate_report`, migrering;
(d) valvets `write_text` får ett sista skydd: en användar-sökväg (ej exakt state) i ett flaggat projekt nekas även om någon
anropar valvfunktionen direkt (ersätter `_guard_single_store` när grinden är på; behålls som fallback när den är av).

### 9.4 Rollback

- **Före första skrivningen efter omkopplingen**: `file_store_switch(rollback)` (markör av + `reload_acl()`); valvet är komplett (aldrig raderat). Omedelbart.
- **Efter**: NC har nyare innehåll. `file_events` ger exakt vilka sökvägar som ändrats sedan omkopplingen; ett omvänt kopieringsverktyg
  (NC -> valv, `files_migrate.reverse`) skriver bara om valvets sha256 fortfarande är manifestets (annars `conflict`, rörs inte).
  Alltså är återställning **inte gratis efter första skrivningen**; det är därför "reversibel" gäller med det verktyget (beslut 12.1).
- Index: samma rensa-och-synka åt andra hållet.

### 9.5 Körbok: första migreringen (ett testprojekt)

Skriven i PR 8, **inte körd**. Ingenting här görs automatiskt: grinden slås på av Jimmy, ett projekt aktiveras av dess ägare
genom ett godkännande i webbens utkorg, och inget av det sker av koden eller av tester. Ett nytt projekt behöver inte migreras:
`project_create` sätter `file_store_active` på ett tomt valv (grinden avgör fortfarande om det spelar roll).

Förutsättningar: PR 1-8 deployade, grinden `memaix.file_store_routing` än så länge **av**, ett testprojekt med `files`-resurs
och `single_file_store: true`, en ägare som kan godkänna i webben, ett färskt Wash-godkännande. Ägaren kör verktygen; skriptet
(`gateway/scripts/migrate_vault_files_to_nextcloud.py`) kör operatören på gateway-värden.

1. **Backup.** På gateway-värden: committa valvet (`git -C <valv> add -A && git -C <valv> commit -m "före migrering"`; aktiveringen
   vägrar ett valv med osparade ändringar) och ta en tarball. Notera commit-hashen. Utan detta stoppar aktiveringen (`backup_missing`).
2. **Slå på grinden** (`memaix.file_store_routing: true` i `memaix.yaml`, omstart). Det ändrar ingenting för ett projekt utan
   markör. Kontrollera `file_store_switch(project, "status")`: `gate_on: true`, `mode: vault`, `active: false`.
3. **Torrkörning.** `python scripts/migrate_vault_files_to_nextcloud.py <projekt>` (utan flaggor). Läser Nextcloud, skriver inget.
   Rapporten visar filer, byte, sha256-träffar och kollisioner. Allt utom `would_migrate`/`already` och en tom kollisionslista
   stoppar här: `conflict` (annat innehåll finns redan), `too_large`, `unroutable`, `shadowed_in_nextcloud` (en Nextcloud-mapp
   som `memory/` döljs av routern: byt namn i Nextcloud), `nfc_twins_in_vault`.
4. **Frys.** `file_store_switch(project, "freeze")`. Skrivning, flytt, radering och återställning nekas; läsning går mot valvet.
   Frysningen är rådgivande för skrivningar som redan är på väg mot Nextcloud (inget lås finns där): vänta en minut; aktiveringen
   kontrollerar dessutom att Nextclouds rot-ETag är oförändrad sedan jämförelsen.
5. **Kopiera.** `python scripts/migrate_vault_files_to_nextcloud.py <projekt> --apply`. `create_only`, läser tillbaka och
   jämför sha256, rör aldrig något som redan finns med annat innehåll. Kör om tills bara `migrated`/`already` återstår
   (utgångskod 0). Högst fyra anrop i sekunden mot Nextcloud.
6. **Jämför.** `file_store_switch(project, "compare")` (upp till 300 filer; större projekt: `... <projekt> --compare` på värden,
   samma rapport och samma sparade resultat). Grön först vid 100 %: varje valvfil finns i Nextcloud med samma sha256, inga
   kollisioner, inga för stora filer, inga läsfel. Extra filer som bara finns i Nextcloud listas men gör den inte röd.
   Jämförelsen sparas (`<data>/file-store/<projekt>.json`, aldrig i valvet) med valvets hash och Nextclouds rot-ETag.
7. **Begär aktivering.** `file_store_switch(project, "activate")` köar en begäran (giltig 24 timmar). Ägaren öppnar webbens
   utkorg, läser förhandsvisningen och godkänner. Vid godkännandet kontrolleras allt på nytt, med `vault_lock` hållet: grind på,
   projektet fryst, jämförelsen grön och högst 30 minuter gammal, valvet oförändrat sedan jämförelsen, Nextclouds rot-ETag
   oförändrad, synken inte pausad, hälsoprov (kvot, skriv, läs tillbaka) och backup. Först då skrivs
   `file_store_active: true` (med `single_file_store`, och frysen bort) i **en** ACL-skrivning och ACL:n laddas om. Misslyckas något
   är ACL:n orörd och svaret säger vilket steg (`compare_stale`: jämför igen). Därefter rensas `nc_file`-indexet och en full
   Nextcloud-synk köas.
8. **Verifiera (Wash).** `files_list`, läs, skriv, flytta och radera en testfil, `file_store_health`, indexfördröjning under 60 s.
   Inget av detta raderar något i valvet.
9. **Rollback.** *Före första skrivningen i Nextcloud:* `freeze`, sedan `rollback` (godkänns i utkorgen). Den kontrollerar att
   Nextcloud inte har något som valvet saknar och stoppar annars med `reverse_needed`. *Efter skrivningar:* `freeze`, kör
   `... <projekt> --reverse` (torrkörning: vad som skulle skrivas tillbaka), sedan `--reverse --apply` (kräver fryst projekt;
   skriver bara om valvets sha256 fortfarande är manifestets, annars `conflict`, och raderar aldrig en valvkopia), sedan `rollback`.
   Efter rollback: `search_reindex(project)` så att indexet följer valvet igen.
    *Filer som raderats i Nextcloud efter aktiveringen* hindrar inte en rollback så länge valvkopian fortfarande har manifestets
    sha256: förhandsvisningen räknar upp dem (antal och de 20 första) och de återuppstår som de var vid aktiveringen. Godkänn bara
    om det är avsett. Godkännandet är bundet till exakt den mängden; ändras den efter köandet nekas det (`expired`, be om på nytt).
    Rollback kräver att jämförelsens manifest finns på posten (`<data>/file-store/<projekt>.json`): utan det syns inte filer som
    raderats i Nextcloud, så en rollback av ett projekt vars valv har användarfiler nekas med `no_compare` (kör en ny jämförelse
    är inte möjligt efter aktivering: använd nödrutinen). Bara ett projekt vars valv saknar användarfiler (aktiverat tomt av
    `project_create`) kan återställas utan manifest. Begäran om rollback läser upp till 300 filer i anropet; den tillåter en i taget
    per projekt och högst en var 30:e sekund (`too_soon`).
    **Nödrutin (break-glass)** när rollback är nekad och inte kan göras ordentligt (Nextcloud nere, synken pausad, över 300 filer,
    manifest saknas): operatören tar bort `file_store_active` och `file_store_freeze` för projektet i `acl.yaml` med `AclWriter`
    (eller återställer `acl.yaml.bak1`), startar om gatewayen, och kör sedan `search_reindex(project)`. Valvkopiorna är orörda, men
    allt som skrivits i Nextcloud sedan aktiveringen syns inte i valvet förrän `--reverse` körts; notera vad som saknas. Gör detta
    bara efter att ha sett att inget annat går, och skriv upp varför.
10. **Städning.** Valvkopiorna ligger kvar; deras borttagning är ett separat mänskligt beslut efter en karenstid (steg 8 i 9.2).

Stannar något: gör inget mer; `unfreeze` återställer skrivning utan att aktivera. Felar samma kommando tre gånger i rad: stanna.

## 10. Säkerhet och Definition of done

### 10.1 Genomgång mot DoD

| Krav | Hur designen uppfyller | Bevis krävs |
|---|---|---|
| Saknad/trasig indata stänger | tom/`..`/NUL/backslash/ickebool-flagga/okänt läge -> nekas; routern nekar look-alikes; ETag-tom/`if_match=""` -> fel | tester per fall, båda lager |
| Samma spärr på varje väg | en `route()`; lista i 9.3; policy-hook (10.4) på varje skrivväg | grep-test: ingen modul skriver användarfil utan routern (som `test_vault_purge.py` gör för unlink) |
| Ägarskap, inte bara identitet | `trash_id` är projekt-bundet (`nc_trash.py:540`); state kräver owner; projektets eget NC-konto är hård isolering; `fileid`-flytt gäller bara inom projektets träd | test: projekt A:s token når aldrig B:s NC/valv/index/trash |
| Interna endpoints på publika portar | webhook (om byggd) med HMAC/hemlighet; ingen ny endpoint annars | granskning |
| Dyra operationer rate-limitade | `_rl` (server.py:301) per anrop; `files_search`/`search_reindex`/`file_store_report` får vikt/lägre tak; pollern har egna budgetar | lasttest |
| Cache går inte att kringgå | nyckel normaliserad (NFC, kanonisk, per projekt), ACL före cache, invalidering vid skrivning | test: `A/b` vs `a/b` vs NFD |
| Beroenden | inga nya (requests, defusedxml finns) | SBOM/Sonar |
| Skydd passar sammanhanget | URL-kodning via `quote` (inte HTML-escape); XML via `defusedxml`; parametriserad SQL i nya tabeller | granskning |

### 10.2 Särskilt för NC-vägen

- **Traversal**: `_safe_rel` (percent-kodar, `%2e%2e` blir literalt namn) + `clean_rel()`; `.trash` spärras i alla publika metoder
  (`files_webdav.py:212`), och NcStore-listning/sökning/synk filtrerar bort det (rot, `:308,527`). Den nya hälsoprobfilen når
  `.trash` bara via en enda dedikerad metod.
- **Skyddsmönstret**: `is_protected` på källa *och* mål, på mappars innehåll (`walk_tree`, `nc_trash.py:447`), för skrivning
  av befintlig fil (`create_only`), på `trash_restore --to_path` (`nc_trash.py:552`). En implementation för båda lagren.
- **Felsträngar utan innehåll**: PR 1 flyttar list/read/`_put` till fast-text-mappning (idag läcker `requests`-fel URL och
  `memaix-<p>` till klient och audit via `str(exc)`, server.py:337). Test: ingen feltext innehåller `://`, kontonamn eller bytes.
- **Audit/index**: audit loggar bara ok/fel + fast text (`_audited`), aldrig innehåll; indexet lagrar chunkar i klartext och
  ger 200-teckens utdrag (`query.py:189`) till collaborator+, så ACL-roll per källtyp (`query.py:20`) och reserverade rader (`:127`)
  gäller oförändrat. **Obs** webben tillåter nedladdning för `reader` (`nc_files.py:54`) medan MCP/sök kräver collaborator:
  befintlig skillnad, ändras inte här men flaggas.
- **Prompt-injektion**: allt innehåll från Nextcloud är otrodd data (AGENTS.md §2, THREAT-MODEL). Människor (och delningsmottagare med
  uppladdningsrätt) kan skriva text som hamnar i sökträffar och `files_read`. Design: ingen läsväg får initiera skrivning
  (ingen auto-kedja, finns), filnamn/utdrag från NC valideras och returneras bara som data, felmeddelanden ekar aldrig innehåll,
  och verktygsbeskrivningarna för `files_read`/`search_all` säger att innehållet är data. Ett additivt fält
  `untrusted: true` på sökträffar från NC är en möjlig förstärkning (beslut 12.1).

### 10.3 Namn från servern

Allt som kommer ur PROPFIND (`href`, namn) går genom `clean_rel()` innan det blir `ref`, DB-rad, loggrad eller svar;
kontrolltecken/`..`/för långa namn hoppas över. macOS-klienter skapar ofta NFD-namn: NcStore slår upp klientens sökväg i
`nc_tree` på NFC-nyckel och använder **den faktiska stavningen** mot servern, med fallback till given stavning.

### 10.4 Hook för `standard.yaml` (planerad efteråt)

I `file_store.py`: `PolicyHook = Callable[[PolicyContext], PolicyVerdict]` med `PolicyContext(project, user, op, rel, to_rel, size, is_new, layer)`.
`verdict` = `allow | warn(msg) | deny(msg)`. Anropas **efter** route/skydd och **före** skrivning i exakt de punkter som skriver:
`files_write`, `files_move` (båda sökvägar), `nc_files_write_binary`, `nc_files_upload` (`files_upload.py`), `nc_generate_report`, migrering/restore.
Standardlistan är tom (no-op). `standard.yaml` (rot i projektets NC-mapp) läses via `NcStore.read_text` med cache + ETag och
tolkas av en framtida `standard_check`; fel i läsningen ger `warn` i läget warn och `deny` i enforce (fail closed). Ingen annan kod behöver ändras då.

### 10.5 Vad Simon/Wash MÅSTE bevisa

Simon (diff-granskning, hög risk, PR 2-6, 8): att `route()` är enda lagerväljaren; att inga användarfiler kan nå valvet i flaggat
läge på någon väg (grep + test); look-alike-/8.3-/NFD-nekande; fail closed vid ickebool-flagga/grind; att feltexter saknar
URL/konto/innehåll; att retry aldrig upprepar ett icke-idempotent anrop efter tvetydigt utfall; att webhook (om byggd) kräver riktig autentisering.
Wash (riktig NC 32, staging-konto): ETag-propagering uppåt; `fileid`/delning/version behålls vid PUT-överskrivning; `If-None-Match: *`
och `If-Match` ger 412; avbruten PUT lämnar ingen halv fil; MOVE `Overwrite: T` (förlust av `fileid`/versioner, för att förkasta alternativet);
`sync-collection` stöds eller ej; versions-DAV; `files_trashbin`-beteende; Activity-API-innehåll och aktörsfält; 429/brute-force-beteende
(per IP?); full migrering av en testkopia med 100 %-kontroll; rollback före/efter första skrivning; avbrott i NC (stoppa tjänsten) -> hårt fel + larm efter 5 min.

## 11. Byggplan

### 11.1 PR:ar (små, var och en granskningsbar och deploybar utan att slå på något)

| # | PR | Innehåll och filer | Ungefärlig storlek | Risk | Beroende | Deploy-effekt |
|---|---|---|---|---|---|---|
| 1 | `fix(Files)`: härda NC-adaptern (rör bara `nc_*`) | `files_webdav.py`: list/read/`_put` via `_dav`-mappning (fast text), 404->`[]` vid list, list av fil -> en post, strikt UTF-8 + tak vid read, sök med tak/`partial`/fel utan tystnad, `getetag/oc:fileid/getlastmodified` i `_propfind`/list (additivt `etag`), PUT `If-Match`, retry/backoff-modul + brytare, skrivprobe; `nc_files.py` följer med | ~350 rader kod + ~450 test, 3-4 filer | medel | - | `nc_*` får bättre fel; inget routas |
| 2 | `refactor(Files)`: `FileStore`, `VaultStore`, `NcStore`, `route()`, grind, `file_store_mode()` | ny `file_store.py` (~350), `files.py` tunnas (guard behålls som fallback när grinden av), `config`-validering, kontraktssvit (3.3) | ~400 + ~450 test | medel | 1 | ingen (grind av) |
| 3 | `feat(Files)`: läsvägar routade + cache + `files_stat` + `nc_*`-grenen för flaggat | `server.py` files_list/read/search + nc_files_list/read/search, `file_store.py` cache, katalogpost, `AI-CLIENTS.md` | ~300 + ~350 | medel | 2 | ingen (grind av) |
| 4 | `feat(Files)`: skrivväg + policy-hook + händelser/tidslinje | `files_write` (`create_only`,`if_match`, tak, protected, owner-state), `nc_files_write*`/upload/docgen routerkontroll, index-handlers via route, `file_events` + `FILE_EVENT_HANDLERS`, skrivpost i tidslinjen, hooken (no-op) | ~450 + ~500 | **hög** (skrivning, skydd) | 2,3, schema-OK | ingen (grind av) |
| 5 | `feat(Files)`: flytt/radering/restore/ångra/indexkrokar via routern | `files_move/delete`, `trash_restore` (policy för vault-post), `_undo_*`, `SEARCH_REINDEX_HOOKS`, dubblettskydd frågetid | ~350 + ~450 | **hög** (data) | 4 | ingen (grind av) |
| 6 | `feat(Search)`: NC-synk (ETag-pollning), `nc_tree`, reindex med sidindelning, rensning av `file`/`nc_file`-rader | `search/nc_sync.py`, loop i `server_http.py`, `search_reindex`, `store.rename_ref`/`updated_at` | ~650 + ~550 | hög (schema, last) | 5, schema-OK, Wash-verifiering 4.2 | pollern körs bara för flaggade projekt med grind på |
| 7 | `feat(Files)`: hälsoprov, larm, `file_store_report` (+ ev. Activity-flöde) | loop, `file_store_health`, kanalanrop, rapportverktyg, katalog, manual | ~450 + ~350 | medel | 6 | larm bara för flaggade projekt |
| 8 | `feat(Files)`: provisionering R4 + migreringsverktyg v2 | mapp + delning + `nextcloud_user`-fält + rollmappning, `file_store_switch` (freeze/activate/rollback), `files_migrate`: jämförelse, `reverse`, körbok | ~500 + ~400 | hög (rättigheter, data) | 5-7 | ingen tills ett projekt migreras |
| 9 | (senare) `standard.yaml` | `standard_check/audit` bakom hooken i PR 4 | separat design | - | 4 | - |

**Noterat i granskningen av PR 2:** frysning mot Nextcloud är rådgivande för skrivningar som redan är på väg (inget lås finns på Nextcloud-sidan), så körboken i PR 8 ska vänta ut pågående skrivningar eller verifiera efter frysningen innan aktivering/rollback. `_system` tillåts under en undermapp i Nextcloud medan `.trash` nekas överallt; det är avsiktligt (`_system` är bara reserverat i projektroten).

**Status PR 2 (byggd):** `file_store.py` med `route()`/`route_move()`, `file_store_mode()`, gate `file_store_routing`, markör `file_store_active`, `file_store_freeze`, `VaultStore`, `NcStore`, `validate_config()`; ingenting kopplat till något verktyg (grind av = oförändrat). Gränssnittet har än så länge `list/stat/read_text/write_text/search`; `move/trash/restore` kommer i PR 5, ETag/`if_match` ger `unsupported` tills PR 1/4. `files.write_file` fick ett valfritt `recheck`-argument (anropas inuti `vault_lock`).

**Status PR 3 (byggd):** läsvägarna `files_list/read/search` och `nc_files_list/read/search` går via `tools/files_routed.py` (`dispatch`): ACL först, sedan grind och markör; allt utom `nextcloud`-läge anropar den gamla funktionen oförändrad. Nytt `files_stat`. Adaptern fick ETag/`getlastmodified`/`oc:fileid` som *nya* metoder (`stat_info`, `list_info`, `read_text_conditional`); `list_files`/`stat`/`read_file` är oförändrade (avvikelse från planen, som lade ETag i PR 1). Läs-cache i `file_store_cache.py` (processglobal LRU 200 poster / 20 MiB, TTL 10 s för stat/list, text bara som validator för villkorlig GET, ingen stale-läsning); `NcStore.write_text` invaliderar. `untrusted: true` på NC-träffar och lägre separat ratelimit (10/min) för NC-sök, bara på den routade vägen. Rotlistan och sökträffar döljer namn som routern skuggar eller nekar. `nc_files_search` med grinden av får inte `untrusted` (oförändrat beteende). Invalidering vid flytt/radering (hela projektet eller trädet) kopplas i PR 4/5.

**Status PR 4 (byggd):** skrivvägen. `files_write` (nya valfria `create_only`, `if_match`) och `nc_files_write` (nytt `if_match`) går via `files_routed.dispatch`; med grinden av är det exakt gamla anropet (`legacy_write_file`/`legacy_nc_write_file`), och ett icke-standardvärde på de nya argumenten nekas där i stället för att ignoreras. Adaptern fick `if_match` (`If-Match` på PUT, 412 ger `PreconditionFailed`, ny felkod `stale`); en `if_match` som inte är ett rent ETag, eller kombineras med `create_only`, nekas före första anropet (`invalid_argument`). Skyddade sökvägar utan `protected=true` skickas create-only; `if_match` mot sådan sökväg nekas. Policy-hooken (`PolicyContext`/`PolicyVerdict`, `register_policy_hook`, standardlistan tom) körs efter router och skydd och före skrivning i NcStore, VaultStore och `nc_write_guard`; en hook som kastar eller svarar fel nekar. `nc_files_write_binary`, `nc_generate_report` (`guarded`) och webbuppladdningen (`nc_write_guard`) fick routerkontroll, hook och cache-invalidering (även vid fel); i övrigt oförändrade med grinden av. Invalidering sker i `finally` så även oklart utfall rensar sökvägen, mappen och förfäderna. `uncertain` upprepas aldrig (ingen probe: sonden i 6.1 är inte byggd). Nytt `file_events.py` (egen databasfil `MEMAIX_FILE_EVENTS_DB`, tabellen `file_events`, idempotent, 400 dagars retention via `purge()` vid öppning, ingen bakgrundsloop) fylls bara för projekt i `nextcloud`-läge, även vid nekade/misslyckade anrop (`ok=0`); `etag` fylls inte än. Sökindex för routade skrivningar: källtyp `file` under rensad sökväg. Ej gjort: tidslinjepost för skrivningar (kräver beslut, se rapporten), `nc_tree`/`nc_sync_state`/`file_store_health` (PR 6/7), flytt/radering/ångra (PR 5), `files_migrate.py` (PR 8).

**Verifierat av Wash mot Nextcloud 32.0.15 (2026-12-02):** `sync-collection` REPORT stöds inte (415), så PR 6 bygger på ETag-trädpollning; ETag propagerar till roten direkt; Nextcloud normaliserar NFD till NFC (ingen syskonfil); `OC-FileId` i PUT-svaret är opakt, numeriskt fileid finns bara via PROPFIND; versions-DAV och Activity API v2 finns; `.part` syns inte i DAV före klart; brute-force-spärr (429) från 12:e felaktiga inloggningen. Ej verifierat: loopback-undantag, strömmande PUT med chunked via requests (413 från Apache; `put_stream` skickar explicit Content-Length).

**Status PR 5 (byggd):** flytt, radering, restore och ångra går via routern när grinden är exakt `true` och projektet aktiverat; allt annat anropar den gamla funktionen oförändrad (`dispatch`, nu med `**kw` vidare till den routade funktionen). `files_move`, `files_delete`, `nc_files_move`, `nc_files_delete`, `trash_restore` och de tre ångra-exekutorerna (`_undo_files_move`, `_undo_nc_files_move`, `_undo_trash_restore`) delar samma omslag (`server._routed_*`). `route_move` kontrollerar båda ändarna (olika lager ger `cross_store`, look-alikes och `.trash` ger `reserved`, fryst projekt ger `frozen`). `NcStore.move/trash/restore` återanvänder `tools/nc_trash.py` oförändrat (MOVE `Overwrite: F`, delningsåterkallelse, pending/aktiv-poster, 14 dagar, protected) men lägger på: policy-hook (`op` = `move` med `to_rel`, `delete`, `restore`), projektlås i processen (5.4), NFD-uppslag av servernamn (bara namn med sammansatta tecken kostar en listning; ett exakt namn vinner, annars det enda NFC-lika servernamnet), fast text även för transportfel, och cache-invalidering i `finally` med nya `ReadCache.invalidate_tree` (sökvägen, allt under den, föräldrar) för båda ändar. Ingen retry på MOVE/DELETE (adaptern: 423 = definitivt nej, som förut); oklart utfall är `UncertainOutcome` (ValueError med samma text som förut). `trash_restore` kontrollerar ägarskap först och nekar sedan en post från valvets soptunna med `legacy_trash` (beslut 4); mål för restore routas som en skrivning. Egen kvot `files_mutation` (30/min) för routad flytt/radering/restore. Indexkrokar: routad flytt/radering/restore uppdaterar källtyp `file` (kvarlevande `nc_file`-rader under gamla platsen tas bort); en återställd fil indexeras, en återställd mapp får vänta på PR 6. Gjort ur checklistan: cache för barn, `file_events.cause` (`denied`/`uncertain`/`failed`, kolumnen läggs till i en PR 4-databas), retention-loop (dagligen, skapar aldrig databasen), `if_match` mot saknad mapp skapar inga mappar (412 direkt). NFD: inget `nc_tree` ännu (PR 6), uppslaget är en listning av förälderfoldern. Ej gjort: händelser för ångra-vägen (exekutorerna loggar ingen `file_events`-rad), indexering av återställd mapp, `trash_purge`/`trash_list` oförändrade.

**Status PR 6 (byggd):** NC-synken. Ny `search/nc_sync.py` (pollare, manager, loop) och `search/nc_tree.py` (tabellerna `nc_tree` och `nc_sync_state` i `memaix-index.db`, `CREATE TABLE IF NOT EXISTS`, inga befintliga tabeller rörs). Loopen `("file_store", "sync_enabled", ...)` är alltid installerad men läser grind och projektmarkör varje runda: grinden måste vara exakt `true` och projektet aktiverat, annars inga anrop, inga tabeller. Per tick: ett `PROPFIND Depth:0` på roten; oförändrad ETag och inget kvar att göra avslutar ticken; annars `Depth:1` bara på mappar vars ETag skiljer sig från senast genomgångna (`nc_tree.indexed_etag`), diff mot lagrat träd, indexering av ändrade filer (källtyp `file`, text ur tillåtelselistan, högst 1 MiB, strikt UTF-8; binär/stor hoppas över utan nedladdning när PROPFIND redan visar det). Flytt (samma `fileid`, i valfri ordning mellan mapparna) byter ref i indexet utan ny embedding (`EmbeddingStore.rename_ref`); borttagna rader ligger som `gone` tills hela diffen är klar och städas då. `root_etag` skrivs först när hela diffen klarats; budget per tick (200 mappar, 25 s, 20 filer) och resten fortsätter nästa tick. Alla anrop går sekventiellt genom en processgemensam takt (högst 4 anrop/s). 401/403 (ny `AuthRefused`) pausar projektet (`paused_reason=auth`, sparas), avbryter ticken direkt och tre sådana stoppar all synk i processen; övriga fel ger exponentiell backoff 30 s till 10 min (`consecutive_failures`). Saknad projektrot är ett fel, aldrig ett tomt träd. `search_reindex(project, cursor)` täcker för aktiverade projekt Nextcloud-filerna (sidindelat med `{partial, next}`; `nc_file`-rader rensas direkt, valvkopior av `file` först efter ett komplett pass; vägrar utan anrop om projektet är pausat), medan oaktiverade projekt är oförändrade. Sökning: `nc_file`-träffar för aktiverade projekt släpps, `file`-träffar får `untrusted: true`. Ändringar utanför gatewayen skrivs till `file_events` med `source=external` (utan innehåll; inget under första passet, högst 200 per pass, en post per ny/flyttad/borttagen mapp; ändring som gatewayen själv gjort de senaste 120 s räknas inte). Ur PR 5-checklistan: flytt med `overwrite` rensar nu `file`/`nc_file`-rader vid och under målet. Ej gjort: PUT-svarets ETag skrivs inte in i `nc_tree` (adaptern ger den inte), så gatewayens egna skrivningar läses en gång till av pollern; NFD-uppslag mot `nc_tree` (10.3) behövs inte eftersom Nextcloud normaliserar till NFC (Wash) och trädet nycklas på NFC; ingen väg för att häva en `auth`-paus (beslut).

**Granskning av PR 6 (Simon), åtgärdat:** en fil med transportfel (502/503/504/429/408/timeout) felräknas nu per fil (tre fäller den, den hamnar sist i kön) och projektet backar först när tre olika filer felar i samma pass eller listning/stat felar; 401 samt 403 på rot eller mapplistning pausar projektet, 403 på en enskild fil är ett filfel (tre olika filer i ett pass pausar) och räknas inte mot processens "tre stoppar allt"; en auth-paus som inte kan sparas hålls i minnet; ett tomt men giltigt listsvar för en rot med fler än 5 filer eller en mapp med fler än 20 barn är ett fel (inget raderas, backoff); `has_recent_gateway` räknar bara lyckade och oklara gatewayhändelser; över taket 200 skrivs en `summary`-händelse (`bytes` = antal tappade); felloggen har bara felklassens namn. Fel per fil räknas i minnet (nollställs vid omstart).

**Checklista PR 7/8 (från granskningen av PR 6):**
- PR 8 (och larm i PR 7): owner-verktyg för att häva en auth-paus (`resume_sync`, PR 8, gjort), med larm via notiskanalen när ett projekt pausas (PR 7, gjort).
- `_move` i synken byter trädrader (`nc_tree`) och indexref (`chunks`) i två separata transaktioner; ett avbrott emellan lämnar en ref som pekar på gammal sökväg tills nästa pass. Gör det i en transaktion med delad anslutning.
- Nedkylning (t.ex. 5 min per projekt) på `search_reindex(cursor="")`; idag begränsas den bara av ratelimiten.
- Ett folder som verkligen tömts med fler än 20 barn (eller en rot med fler än 5 filer) ger fel och backoff tills någon tittar: avsiktligt.

**Status PR 7 (byggd):** hälsoprov, larm, skrivbrytare och rapport. Ny `file_store_health.py` (tabellen `file_store_health` i `memaix-index.db`, `CREATE TABLE IF NOT EXISTS`, skapas först när ett aktiverat projekt ses; ingen tabell och inga anrop för oaktiverade projekt) och loopen `("file_store", "health_enabled", ...)`, alltid installerad men grind och markör läses varje minut. Varje minut: läs vad pollaren redan vet (auth-paus, fel i rad) utan anrop mot Nextcloud; var 15:e minut (var minut medan provet felar) ett prov på tre anrop genom pollarens gemensamma takt: kvot-PROPFIND, skrivning av ett slumpat token till en fast fil (`.trash/_probe/health.txt`, aldrig i sökindex eller tidslinje, skrivs över, raderas aldrig så att Nextclouds papperskorg inte fylls) och läsning tillbaka. Ett nekat prov (401/403) pausar projektet via `SyncManager.report_refusal` efter ett enda anrop; ett pausat projekt, eller en process som stoppat all synk, provas aldrig. Larm via samma mejlkanal som `booking.watch_to` (`memaix.file_store.alert_to` + `alert_project`): auth direkt, övrigt efter 5 minuter, upprepas efter 6 timmar, "återställt" en gång; innehållet är projektnamn, felklass och tid. Utan kanal bara en loggvarning, och larmet räknas inte som skickat. Skrivbrytare (`write_breaker.py`, processminne): fem lagringsfel i rad eller ett nekat inlogg (401) stoppar skrivning/flytt/radering/restore (`NcStore` och `nc_write_guard`, alltså även binär skrivning, rapport och uppladdning) med felkoden `write_paused` utan att något skickas; 401 öppnar direkt och i 5 minuter, annars 30 s, därefter ett enda försök. En `Tap` runt adaptern räknar det adaptern kastar innan verktygen (nc_trash m.fl.) gör om det till ett vanligt ValueError. Ett 401 vid skrivning pausar synken via samma väg som pollaren (`SyncManager.report_refusal`: sparas, räknas mot "tre stoppar allt", larmas av hälsoloopen), och så länge synken är pausad för auth (eller processen stoppat all synk) släpps ingen skrivning igenom och inget provförsök görs; ett trasigt pauskontroll-svar stänger. 403 på en skrivning är begärans eget (lås, skanner, ACL) och räknas inte; 5xx (inklusive 500/507) räknas som lagringsfel; ett svar som visar att servern svarar stänger brytaren i provläge och ett neutralt försök lämnar den aldrig öppen. Purge (verktyg och auto-purge) och `nc_share_link` går genom samma spärr. Ett nekat inlogg räknas en gång per paus mot "tre stoppar allt". Hälsoprovet pausar bara vid 401 eller 403 på själva roten (kvot-PROPFIND); 403 på provfilen är ett lagringsfel. Reindex-nedkylningen startar först när återställningen lyckats. Bara lagringsfel räknas (inte exists/stale/protected/not_found). Adaptern ger nu `AuthRefused` även för 401 på MOVE och på MKCOL under flytt/skrivning. Ett nekat inlogg vid skrivning blir nu `unavailable` (tidigare `uncertain`; ingenting skrevs). Nytt verktyg `file_store_health(project)` (owner, read-only, ingen Nextcloud-anrop, `{active:false}` för oaktiverat projekt, inga hemligheter). `search_reindex` från början (cursor "") har 5 minuters nedkylning per projekt, kontrollerad före valvdelen. Ej gjort: Activity-flöde (Wash har bekräftat API:t men pollningen ger redan `source=external`), owner-verktyg för att häva auth-paus (PR 8, körboken gäller), paus-kontroll på läsvägar (varje läsning mot ett nekat konto är ett nytt inlogg), `_move` i en transaktion, `file_store_report` enligt 7.2 (ersatt av `file_store_health`). Brytaren vid restart börjar stängd. Provfilen skrivs under `.trash` och ändrar rotens ETag var 15:e minut: pollaren gör då en extra Depth:1 på roten. Att skriva över samma fil ger en filversion och en Activity-post var 15:e minut i stället för papperskorgsposter (beslut: kan bytas mot ett annat prov, och Activity-flödet i 4.4 måste då filtrera bort provfilen).

**Checklista efter granskningen av PR 7:**
- Läsvägar kontrollerar inte auth-pausen: medvetet utelämnat i PR 7 (varje läsning mot ett nekat konto är ett nytt inlogg); PR 8 eller senare.
- `settle(None)` (en lyckad skrivning) nollställer felräknaren även vid blandad trafik: medveten avvägning, brytaren mäter fel i rad.
- `release_trial` kan i ett race ge tillbaka någon annans provförsök: värsta fallet är ett extra försök, aldrig oändligt många (varje försök som misslyckas öppnar brytaren igen).
- Provförsöket tas precis före anropet (`Guarded`, `NcStore._put`/`_call`, `nc_write_guard`), efter ACL- och argumentkontroller; ett anrop som stoppas tidigare, eller kastar lokalt, lämnar tillbaka det. 507 är begärans eget (kvoten syns i hälsorapporten) och räknas inte.

**Körbok: häva en auth-paus** (`nc_sync_state.paused_reason = 'auth'`, projektet synkas inte tills den hävs). Gör bara detta när orsaken är åtgärdad. Sedan PR 8 görs det av projektets ägare med `file_store_switch(project, "resume_sync")`, aldrig med ett SQL-kommando:
1. Kolla varför: gäller 401 på projektets Nextcloud-konto (lösenordet i valvet/`password_ref` stämmer inte, kontot låst eller borttaget)? Logga in manuellt med kontot mot Nextcloud (ett försök) och kontrollera att Nextclouds brute-force-lista inte spärrar gatewayens IP (`occ security:bruteforce:attempts <ip>`).
2. Först när inloggningen fungerar: `file_store_switch(project, "resume_sync")`. Verktyget skickar **ett** anrop med projektets inloggning och häver pausen bara om det lyckas. Nekas inloggningen igen ligger pausen kvar och verktyget vägrar nya försök i en timme (`cooldown`).
3. Verktyget vägrar (`sync_stopped`) om processens räknare stoppat all synk (tre nekade inloggningar): då krävs omstart av gatewayen. Omstart behövs också om pausen bara låg i minnet och inte kunde sparas (`not_saved`).
4. Följ loggen: kommer ett nytt nekande pausas projektet igen efter ett enda försök. Anropa aldrig verktyget om och om utan att ha ändrat något: varje försök räknas av Nextclouds brute-force-skydd.

**Status PR 8 (byggd):** provisionering R4, migreringsverktyg v2 och `file_store_switch`. Allt är avstängt som standard: grinden slås inte på, inget projekt aktiveras av koden, och testerna kör bara mot temporär konfiguration och en fejkad Nextcloud.
- *Migrering* (`files_migrate.py`): torrkörningen (`apply=False`, standard) läser nu Nextcloud och rapporterar filer, byte, sha256-träffar och kollisioner utan att skriva något. `compare()` läser båda sidor och är grön först vid 100 % (mängd, antal, sha256 per fil, inga kollisioner, inga för stora filer, inga läsfel, rot-ETag läsbar); `extra_in_nc` listas men gör den inte röd. Kollisionsrevisionen använder routern (`file_store.nextcloud_owns`): Nextcloud-namn som routern ger till valvet eller nekar, NFC/NFD-tvillingar i valvet, valvfiler som routern inte skulle skicka. `reverse()` (Nextcloud -> valv, torrkörning som standard) skriver bara om valvets sha256 fortfarande är manifestets, annars `conflict`; en ny fil skapas exklusivt; en fil som försvunnit ur Nextcloud rapporteras (`gone_in_nc`) och valvkopian ligger kvar; Nextcloud-namn som tillhör valvets state (`memory/`, `shared/om-*.md` ...) skrivs aldrig tillbaka. Ny `vault_fs.write_bytes` (samma kontroller som `write_text`, vägrar länk i sökvägen, temp-fil och atomär placering). Varje Nextcloud-anrop går genom en `pace`-funktion (den gemensamma takten). Manifest och jämförelseresultat sparas som en liten JSON-fil per projekt (`file_store_state.py`, `<data>/file-store/<projekt>.json`), inte i valvet och inte i någon tabell.
- *`file_store_switch(project, action)`* (`tools/file_store_switch.py`): `status`, `compare`, `freeze`, `unfreeze`, `resume_sync` direkt för en ägare; `activate` och `rollback` köas i utkorgen och godkänns bara av en ägare i webben (`_WEB_ONLY_TOOLS`, som `trash_purge`: inte via `outbox_approve`, inte via dialog, inte av den som bad). Aktiveringen sker under `vault_lock` med samma nyckel som `VaultStore`, kräver grind på (strikt boolean), fryst projekt, grön jämförelse högst 30 minuter gammal, oförändrat valv (hash), oförändrad Nextcloud-rot-ETag, synk som inte är pausad, hälsoprov och ett valv i git utan osparade ändringar, och skriver markören, tar bort frysen och laddar om ACL:n i **en** `AclWriter.update` som kontrollerar om allt på filen som den är just då. Rollback kräver fryst projekt och att en torrkörning av `reverse` visar att Nextcloud inte har något som valvet saknar (annars `reverse_needed`); den kräver inte grinden. Fasta felkoder, aldrig sökväg, URL eller konto i ett svar.
- *Provisionering* (`nextcloud_folder.py`): `project_create` gör mappen `Memaix – <projekt>` som projektkontot, pekar `files.url` dit, delar den med ägarens `users.<id>.nextcloud_user` (strikt sträng; utan fält delas inget) med rollens rättigheter (reader=1, collaborator=15, owner=31; adaptern tar inga andra tal) och sätter `file_store_active` när mappen finns. Ett misslyckat steg rapporteras (`folder`, `shared`, `folder_note`, `share_note`) och raderar aldrig något i Nextcloud; då behåller projektet kontots rot och ingen markör.
- *Auth-paus:* `resume_sync` (ägare) skickar ett enda anrop och häver pausen bara om det lyckas; en nekad inloggning stänger nya försök i en timme; vägrar medan processen stoppat all synk. Körboken ovan är omskriven.
- *Skript:* `gateway/scripts/migrate_vault_files_to_nextcloud.py` har `--compare` och `--reverse` (båda torrkörning om inte `--apply`); `--reverse --apply` kräver ett fryst projekt. Skriptet rör aldrig ett projekt som redan är aktiverat (utom `--reverse`).
- *Frysen före aktivering:* `file_store_freeze: true` nekar nu, med grinden på, varje skrivväg även i ett projekt som inte är aktiverat än (`files_write`, `nc_files_write`, binär skrivning, rapport, webbuppladdning, flytt, radering, återställning och ångra-vägarna; `files_routed.refuse_if_frozen_before_activation`, `dispatch(..., writes=True)`, `nc_write_guard`). Utan detta hade körbokens steg 4 varit verkningslöst eftersom routern bara körs för aktiverade projekt. En frysflagga som inte är en riktig boolean nekar skrivning (fail closed). Med grinden av ändrar flaggan ingenting. Läsning påverkas aldrig.
- *AclWriter:* skrivlåset är nu per fil och inte per instans (varje anropsställe skapar sin egen `AclWriter`), så att en ACL-skrivning från webbadmin, projektskapande eller `file_store_switch` inte skriver över en annans ändring.
- *Granskningsrunda 1 (Simon):* godkännandet binds till jämförelsen (`vault_digest`, `root_etag` i utkorgsradens `args`; en väntande rad med äldre värden återanvänds inte), jämförelsen läser rot-ETag före och efter, rollback accepterar filer raderade i Nextcloud när valvkopian är oförändrad (med uppräkning i förhandsvisningen) och nödrutin finns i 9.5, `freeze` kräver grinden på, `resume_sync` har en global spärr (ett nekat försök stoppar alla projekt i en minut), regexen använder `fullmatch`, och `execute_pending` skickar bara klassnamnet för oväntade fel.
- *Granskningsrunda 2 (Simon):* `execute_pending` släpper bara igenom text från fel som definieras i det här paketet (`AccessError`, `AccessDenied`, `SwitchRefused` ...) och rena `ValueError`/`PermissionError`; biblioteksfel (`requests.InvalidURL`, pydantic) ger fast text med klassnamn. Rollback-begäran har samma plats och 30 s spärr som `compare`; rollback kräver manifest när valvet har filer; förhandsvisningen escapar alla tecken i kategorierna Cc, Cf, Zl och Zp; `_gone_digest` skiljer namn med NUL; `fullmatch` även i `nextcloud_provision.py` och `mailbox_admin.py`.
- *Ej gjort:* rollsynk i `set_member` (8.4: delningens rättigheter följer inte ett rollbyte; drift rapporteras inte än); Activity-flöde; paus-kontroll på läsvägar; `_move` i synken i en transaktion; `rollback` av ett projekt med fler än 300 filer (kontrollen ryms inte i ett anrop; operatörsskriptet har ingen motsvarande godkänd väg än); rollback när Nextcloud inte svarar eller synken är pausad (nekas: ingen kan visa att Nextcloud saknar nyare innehåll).

**Checklista efter granskningen av PR 8:**
- Delningens rättigheter återkallas eller uppdateras inte vid rollbyte eller när en ägare tas bort (§8.4 är inte byggd): RAID, drift rapporteras inte än.
- `AclWriter._write_atomic` skriver `acl.yaml` på plats (krävs av bind-mounten); en krasch mitt i skrivningen kan ge en trasig fil (`.bak1` finns). Backlog.
- Operatörsskriptet tvingar inte ett fryst projekt vid `--apply` (framåt); bara `--reverse --apply` kräver frysning. Frysen vid kopiering är körbokens ansvar.
- Backupkontrollen kräver bara ett rent träd med minst en commit, inte att commiten är färsk eller att tarballen finns.
- Hälsoprovet skriver under `.trash` och ändrar rotens ETag. Ett prov (aktiveringens eget, eller en annan) mellan jämförelsen och aktiveringen ger `nextcloud_changed`; aktiveringen läser ETag före sitt eget prov så att det inte räknas mot sig själv. Wash ska verifiera ETag-beteendet mot Nextcloud 32; överväg annars att ta provet före jämförelsens ETag-läsning.
- Jämförelsen läser rot-ETag före och efter filläsningen; en ändring emellan gör den röd (`nextcloud_changed`).
- Godkännandet av `activate` är bundet till jämförelsens `vault_digest` och `root_etag` (och rollback till mängden raderade filer); en nyare jämförelse gör en väntande begäran stale.

**Att ta med i PR 5/6 (från granskningen av PR 4):** `file_events.ok=0` täcker både nekat och oklart utfall: lägg en orsakskolumn (`denied`/`uncertain`/`failed`). Retentionen (400 dagar) körs bara när butiken öppnas: lägg en bakgrundsloop. En `if_match`-skrivning mot en saknad fil kan skapa föräldramappar (MKCOL) innan 412 kommer. NFD-uppslag mot `nc_tree` (10.3) behövs för att inte skapa syskonfil när en befintlig fil har NFD-namn: PR 4 skriver alltid den rensade NFC-stavningen på alla skrivvägar. `if_match` nekar komma och `*` (ingen lista, inget jokertecken).

**Att ta med i PR 6 (från granskningen av PR 5):** en flytt med `overwrite=true` lägger det gamla målet i soptunnan, men indexraden (`file`) för det gamla målet blir kvar tills flytten indexerar det nya innehållet under samma ref. Rensa i PR 6 (rensning av `file`/`nc_file`-rader, synk) så att en rad aldrig pekar på ersatt innehåll. Ångra-vägarna loggar nu `file_events` med verktyget `undo:<verktyg>`.

**Checklista PR 4/5 (cache, från granskningen av PR 3):** varje skrivande väg mot Nextcloud ska anropa `ReadCache.invalidate` (grinden får inte slås på före detta): `files_write`/`nc_files_write*`, `nc_files_upload`, `nc_generate_report`, mkdir (även implicit via skrivning), `files_move` (båda ändar), `files_delete`, `trash_restore` (mål) och ångra-vägarna. `invalidate` tar idag bort sökvägen, dess lista, föräldern och förfäderna men **inte barnen**: vid flytt och radering av en mapp måste barnens poster också bort (använd `invalidate_project` tills prefixborttagning finns). Osäkert utfall invalideras också.

Totalt ca 3 400 rader kod + 3 500 testrader över 8 PR:ar; PR 1 och 2 kan byggas parallellt i varsin worktree. Dokumentuppdatering (AI-CLIENTS.md, FEATURE-NEXTCLOUD-BACKEND.md, USER-MANUAL, katalog) ingår i
respektive PR (AGENTS.md §6b.3). Efter varje merge: SonarQube-passet.

Grinden slås på först när PR 1-7 är mergade och Wash godkänt; den ändrar då ingenting förrän ett projekt **aktiveras** med
`file_store_switch` (9.2), först ett testprojekt, sedan ett i taget i den ordning Jimmy väljer. Alternativet (bara grind + flagga) hade
omkopplat alla redan flaggade projekt samtidigt utan förkontroll, och de hade tappat `nc_file`-sökträffar tills pollern hunnit ikapp.

### 11.2 Testplan

- **Enhet med fejkad NC**: lyft `_Nc` (`tests/test_nc_trash.py:51`, stöder PROPFIND/MKCOL/PUT/GET/MOVE, OCS, timeout-efter-lyckad-flytt,
  deferred MOVE) till delad `tests/fake_nc.py` och utöka: `getetag` med propagering uppåt, `oc:fileid`, `If-Match/If-None-Match`+412,
  `ETag`-header i PUT-svar, 429/503/`Retry-After`, tidsstyrt latens, räknare per metod, "timeout efter lyckad PUT". `_Dav`
  (`tests/test_single_file_store.py:34`) och `_FakeFilesBackend` (`tests/test_nc_files_server.py:21`) konsolideras.
  Serverfixturen (`wired`, `test_nc_files_server.py:44`) bygger ACL + SQLite-butiker i `tmp_path` och registrerar en fejk i registret.
- **Kontraktssvit** (3.3) mot båda lagren; **nekandematris** (ingen grant, reader, disabled, andra projektets token, service-klient utanför lista);
  **fail-closed-tester** (ickebool, tom, NUL, look-alikes); **dubbletter** (migrerat projekt: sök ger varje fil en gång); **retry**
  (tvetydig PUT -> probe, aldrig dubbel); **omkoppling** (trådad skrivning under flip hamnar i rätt lager).
- **Integration (Wash)**: 10.5, riktig NC 32, staging-projekt och testkopia av ett valv.
- **Prestanda**: p50/p95 per verktyg valv vs NC; 1 000 filer/50 mappar: vilopollning = 1 anrop, en ändrad fil <= djup+1 PROPFIND,
  tid/minne för full omindexering, HTTP-anrop per `files_search`, 8 samtidiga anrop.

## 12. Öppna beslut och risker

### 12.1 Beslut som Jimmy måste ta före bygget

1. **Grind + aktiveringsmarkör** (`memaix.file_store_routing` default av, plus `file_store_active` per projekt som bara `file_store_switch` skriver).
   Alternativ: grinden som projektlista, eller en körbok som förkontrollerar och reindexerar *alla* redan flaggade projekt vid grind-på. Markör rekommenderas.
2. **Schemaändringar** (kräver ja): nya tabeller `nc_tree`, `nc_sync_state`, `file_store_health`, `file_events`; ev. kolumner `client`/`bytes` i `actions`
   (rekommendation: nej, text i summary). **Källtyp** `file` (rekommenderas) eller `nc_file` för aktiva projekt. **Var `.trash` bor** (projektmappen eller kontots rot).
3. **Hur ETag och "cached" exponeras**: rekommendation additivt (`files_list`, `files_stat`, valfria argument), `files_read`/`files_write` orörda. Alternativ med
   dict-returer bryter schemat och förs inte utan separat beslut. Stale-läsning vid avbrott = nytt verktyg, eller aldrig.
4. **Gamla vaultposter i soptunnan** i flaggat projekt: neka återställning (rekommenderas, enklast) eller kopiera till NC.
5. **Omvänd migrering som rollback** (`files_migrate.reverse`, byggs i PR 8) är det enda sättet att backa efter första skrivningen.
6. **NC-användarmappning och rättigheter** (8): `users.<id>.nextcloud_user`, reader=1/collaborator=15/owner=31, drift bara rapporterad.
7. Activity-flöde (vem) och webhook? Rekommendation: pollning först, Activity i PR 7 om Wash bekräftar API:t, webhook inte förrän den behövs.
8. `untrusted: true` på NC-sökträffar (10.2).

### 12.2 Risker

| Risk | Allvar | Mildring |
|---|---|---|
| Nextcloud som enda felpunkt för användarfiler | hög | hårda fel, brytare, larm efter 5 min, state ligger kvar i valvet; backup/restore-plan för NC (`BACKUP.md`) måste omfatta projektkontona |
| Latens: disk (µs) mot HTTP (20-200 ms), `files_search` N+1 | medel | tak, ETag-cache, index för sök, mät i PR 3 |
| Kostnad per anrop och Nextclouds last; 429/brute-force-skydd | medel | retry med `Retry-After`, brytare, pollerns budget, paus vid 401, mät per IP-beteende (Wash) |
| Stora filer | medel | tak 1 MiB text-skrivning, 5 MiB MCP-binärt, 10 MiB webb; läs >tak nekas med pekare; inga kedjade uppladdningar i denna design |
| Samtidighet med människor | medel | `If-Match`, versionshistorik, `Overwrite: F`; sist-skriver-vinner kvarstår för anrop utan `if_match` |
| Kvot: `.trash` + versioner räknas mot 2 GB; autorensning av som standard | medel | rapport visar kvot, larm vid 80 %; kvot kan höjas i provisioneringsblocket (`occ_ssh` tillåter max 20 GB) |
| Rankingen ändras när indexet täcker hela NC (oordnad kandidatgräns, ingen `ORDER BY rank`) | medel | dokumenterad (4.1); separat uppgift att rätta; mät före/efter på ett migrerat testprojekt |
| Frysfönster och omkoppling i en process (`vault_lock` når inte andra processer) | medel | frysflagga + enprocess-gateway (som idag); kontrolleras i granskning |
| Obekräftade NC 32-antaganden (ETag-propagering, `sync-collection`, `.part`-skrivning, webhook-app, Activity) | medel | Wash verifierar *före* PR 6; designen faller tillbaka på full `Depth:1`-trädvandring med sparad markör om propagering saknas |
| Originalkravet ej läst i fulltext; namnskuggning (NFC/NFD, `memory/` i NC) | låg | stäm R1-R10 mot filen före PR 1; förkontroll (9.2), NFC-uppslag (10.3) |

### 12.3 Beslut (Jimmy, 2026-12-01: "ja till rekommendationerna")

1. Grind (`memaix.file_store_routing`, default av) plus aktiveringsmarkör per projekt (`file_store_active`, skrivs bara av `file_store_switch`). Beslutat.
2. Schemaändringar godkända: nya tabeller `nc_tree`, `nc_sync_state`, `file_store_health`, `file_events`; inga nya kolumner i `actions`; källtyp `file` för aktiva projekt; `.trash` ligger kvar i projektmappen. Beslutat.
3. ETag och `cached` exponeras additivt (`files_list`, `files_stat`, valfria argument); `files_read`/`files_write` orörda. Jimmy har informerats om avstegen från kravets ordalydelse (R5: ETag inte i svaret från skriv-/läsverktygen; `files_search("/")` täcker inte `memory/`/`backlog/` i aktiva projekt, de söks via `search_all`) och har inte invänt. Beslutat.
4. Gamla poster i valvets soptunna i ett aktiverat projekt: återställning nekas med tydligt fel. Beslutat.
5. Omvänd migrering (Nextcloud till valv) byggs som rollback i PR 8. Beslutat.
6. Mappning av roller till Nextcloud-rättigheter: reader = 1, collaborator = 15, owner = 31; gatewayn upprätthåller ACL ändå; drift bara rapporterad. Beslutat.
7. Pollning först; Activity i PR 7 om Wash bekräftar API:t; ingen webhook förrän den behövs. Beslutat.
8. `untrusted: true` på sökträffar från Nextcloud. Beslutat.

Avsteg från punkt 1 (PR 8): `project_create` får skriva `file_store_active` för det nyss skapade, tomma projektet (det finns inget att migrera); allt annat aktiveras bara av `file_store_switch`.

Övrigt beslutat samma dag: backupen av Nextcloud är dagligt med 3 dagars retention (avviker medvetet från R7:s 30 dagar: ingen disk), eget restic-repo på alienqronk; larm via `jimlov-larm` (kräver `installed:true` och `maintenance:false`). Originalkravfilen (`production/MEMAIX-REQ-single-master-file-store-v0.1-proposal.md`) är läst i fulltext mot R1-R10. Flaggan slås inte på för något projekt förrän Jimmy säger till (D3).
