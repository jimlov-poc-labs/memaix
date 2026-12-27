# Kollegarelä: agenter frågar varandra via en gemensam kö, drift och återställning

Status: **på och i drift sedan 2026-12-13 (kontrakt v1).** Kontrakt v2 (duplex, två mottagare, policymatris, se nedan) är byggt i gatewayn
(skiva S2 i planen `plan/kollega-paket-2026-12-26`) men inte driftsatt. Codex-arbetaren och instruktionsmallarna per `mode` (skiva S3) finns i paketet `kollega-worker/` (se README där). Arbetaren på iMacen körs som launchd-tjänst `se.jimlov.kollega-worker`, och ChatGPT-klienten är pinnad i `kollega.allowed_client_ids`. Design och granskning:
`~/tools/duet/docs/kollegarela-design.md` och `kollegarela-granskning-2026-12-13.md` (granskningen har företräde).

## Vad det är
Två MCP-verktyg, `kollega_ask` (lägger frågan i kön och svarar direkt med ett jobb-id, väntar aldrig) och
`kollega_result(id)`. Frågan hämtas av en arbetare på iMacen via två REST-vägar, `GET /api/kollega/next` (long-poll) och
`POST /api/kollega/answer/{id}` (svar, eller `status: "working"` som hjärtslag). Arbetaren är medvetet **inte** ett MCP-verktyg,
så ChatGPT kan aldrig förfalska ett svar. Kön är en egen SQLite-fil, `/data/memaix-kollega.db` (rättigheter 600).
Svaret är underlag, aldrig en order. Webbvägen kör Claude helt utan verktyg (`ask_claude.py --no-tools`).

## Kontrakt v2 (duplex: en kö, två mottagare)
Bakåtkompatibelt: ett v1-anrop (bara `topic` + `question`) är `mode: ask`, `target: claude`, utan tråd, med samma beteende som förut.

`kollega_ask(topic, question, target="claude"|"codex", mode="ask"|"review"|"second_opinion"|"discuss", thread_id?, context?, expected_output?, idempotency_key?, conversation_id?)`
svarar direkt `{id, thread_id, status, target, mode, note}` (väntar aldrig). `kollega_result(id)` ger `{id, status, target, mode, thread_id, thread_turns_left,
thread_expires_at, answer?, err?, note?}`; `status` är queued, claimed, done, failed eller expired.
- `topic`: `[a-z0-9][a-z0-9-]{0,39}` (v1-regeln behålls). `question` max 4000 tecken, `context` max 20000, `expected_output` max 500.
- Kontrolltecken (utom tab, radbrytning, CR), lösa surrogater och dubbelriktade styrtecken nekas (`bad_chars`). Hemlighetsskanning av alla tre textfält:
  kända nyckelformer, JWT, privata nycklar, `password=`-liknande tilldelningar nekas med `secret_suspected`, och texten lagras inte. Skanningen är en hjälp, inte en garanti.
- `thread_id`: utelämnad = ny tråd (servern skapar 32 hex). Satt = fortsätt: samma ägare, samma klient, samma topic och samma target, annars `not_found`.
  Högst 4 fråga/svar-par (`thread_full`), inget jobb får vara öppet i tråden (`thread_busy`), och tråden dör 1 h efter senaste aktivitet (`thread_expired`).
- `idempotency_key`: bunden till ägare, klient och en hash av hela begäran (topic, tråd, target, mode, fråga, context, expected_output, roll). Samma nyckel och annan hash
  ger `idempotency_conflict`; samma begäran ger tillbaka samma id utan nytt jobb. Nyckeln returnerar aldrig ett svar.
- `mode`: `ask`, `review`, `second_opinion` stöds. `discuss` är ett giltigt värde men nekas med `mode_not_supported` tills båda mottagarna körs i drift.
  Fasta instruktionsmallar per mode hör till ARBETAREN; gatewayn bär bara data och bygger aldrig en prompt.
- Arbetaren får vid hämtning `id, topic, question, target, mode, thread_id, turn, context, expected_output, sender_role, deadline, claim_token`.
  **Kontrakt mot arbetaren:** verktygspolicyn härleds ur `sender_role`, inte ur något annat. `web` betyder indata utifrån och körs utan verktyg.
- Inte byggt i S2 (kvar): `structured`/`responses[]` med agent och modell, `wait_ms`, `kollega_cancel`, `target: both`.

### Policymatris (vem får rikta sig mot vem)
Avsändarens roll är pinnad i konfigen per klient-id (`kollega.clients`) och avgörs av den verifierade tokenklienten, aldrig av en parameter.
Allt som inte står i tabellen nekas. En obekant, opinnad eller ogiltig roll nekas, och likaså ett id som den gamla `allowed_client_ids` och `clients` är oeniga om (`AccessDenied`, fast text).

| Roll (klient) | target `claude` | target `codex` |
|---|---|---|
| `web` (ChatGPT i webbläsaren, indata utifrån) | tillåtet (körs utan verktyg) | **nekas**: `target_forbidden_for_sender` |
| `claude_code` (lokal) | nekas (självslinga) | tillåtet |
| `codex_cli` (lokal) | tillåtet | nekas (självslinga) |
| obekant / opinnad / ogiltig | nekas | nekas |

Skälet: `codex` körs med full åtkomst på användarens maskin. Text som ChatGPT läst på webben får aldrig kunna styra den, därför når bara lokala, pinnade klienter `codex`.
Samma matris gäller i andra änden: en arbetare hämtar bara jobb vars avsändarroll matrisen låter rikta sig mot arbetarens target, **och** vars (klient, roll) fortfarande är pinnad i
konfigen *just nu*. `claim` räknar om det i varje poll-varv ur konfigen, inte ur vad som gällde när jobbet köades: ompinnas en klient eller tas den bort lämnas dess köade jobb aldrig ut, de
markeras `expired` med felkod `denied` och innehållet rensas direkt. `kollega_result` visar inget jobb som rollen inte längre får rikta sig mot.

Ägande: exakt en ägare som i v1. Jobb och trådar tillhör (ägare, klient): ett id eller en tråd från en annan ägare eller klient är `not_found`, som ett saknat id.

### Parkoppling: godkänn en ny klient med ett klick (skiva S4)
I stället för att slå upp klient-id med `hydra list oauth2-clients` och skriva `kollega.clients` för hand kan ägaren godkänna en ny klient i webbgränssnittet.
1. En **opinnad klient som tillhör ägaren** (t.ex. en nyregistrerad ChatGPT-koppling) anropar `kollega_ask` eller `kollega_result`. Den nekas som förut (`kollega: denied`), men klient-id:t noteras som **väntande**:
   klient-id, först sedd, senast sedd och antal anrop. **Ingen frågetext sparas** (anropet nekas före kön). Visningsnamn sparas inte: Hydra-namnet är registrantens eget och slås inte upp på nekad väg, så sidan visar klient-id.
   Bara ägarens egen, verifierade och ACL-kontrollerade klient noteras, och bara när `kollega.enabled: true`; en annan användare, en tjänsteklient eller ett avstängt relä lämnar inget spår.
2. Ägaren öppnar **Kollegarelä** i webbgränssnittet (`/app/kollega`, i menyn för admin). Där visas väntande klienter, rollerna i klartext (med varning att webbkopplingen aldrig ska få `claude_code`/`codex_cli`)
   och en rollväljare **utan förval**. **Godkänn** (efter en bekräftelseruta med rollens följder) eller **Avvisa** (glöm; klienten dyker upp igen om den anropar igen). Godkända klienter kan få ändrad roll eller tas bort på samma sida.
3. Ett godkännande lagras i tabellen `kollega_pins` (ägare, roll, tid, vem som godkände) i kön `memaix-kollega.db`. `policy.load_config` läser **både** `kollega.clients`/`allowed_client_ids` och tabellen vid varje anrop.
   Samma roll i båda är OK. **Olika roller för samma id nekar klienten helt** (fail closed), och ett id som står i `memaix.yaml` kan inte godkännas eller ändras i sidan (`pinned_in_config`): filen har företräde. Pins för en annan ägare än `owner_user` är overksamma.
4. Ändrad roll eller borttagen pin gäller vid nästa anrop. Jobb som redan ligger köade under den gamla rollen markeras `expired`/`denied` direkt och texten rensas (och `claim` nekar dem ändå, eftersom den läser den nya kombinerade pinningen i varje poll-varv).
5. Tak och livslängd: högst **20 väntande per ägare** (en full lista släpper nya id, den kastar ingen ut) och **7 dygn** utan nytt anrop (TTL tillämpas vid läsning, inte bara av städningen, så en gammal post kan aldrig godkännas).

Skydd på sidan: bara en inloggad webbsession (signerad kaka) kan godkänna, **aldrig** ett MCP- eller bearer-anrop, så webbkopplingen kan inte godkänna sig själv. Användaren måste vara den konfigurerade ägaren med uttrycklig `owner`-grant
(admin räcker inte), inte avstängd, och en admin-ägare måste ha giltig MFA-kaka som vid övriga adminskrivningar. Alla andra får samma 403 oavsett om reläet är på eller av. Skrivande anrop kräver dessutom en CSRF-token (hämtas av sidan med GET,
bunden till användaren), `Origin` från samma värd och JSON-innehåll; övriga adminsidor förlitar sig på SameSite-kakan ensam. Varje ändring loggas (klient-id och roll). Funktionen är av tills `kollega.enabled: true`.
**Schema:** två nya tabeller (`kollega_pending`, `kollega_pins`) skapas i `memaix-kollega.db` när gatewayn startar, även med funktionen avstängd. Det kräver Jimmys ja före driftsättning (som v2-migreringen).

### En kö, en arbetare per target
`GET /api/kollega/next?target=claude|codex` hämtar bara jobb för det targetet; `answer` och hjärtslag är bundna till jobbets target. Arbetarens service-klient har en tillåten
target-lista i konfigen (`kollega.workers`), och ett target utanför listan ger 403. Utelämnad `target` betyder `claude` (en v1-arbetare fungerar oförändrad) och kontrolleras mot samma lista,
så en codex-arbetare som glömmer parametern nekas. Varje target har sin egen kanal i kön: en arbetare i taget per target, egen liveness (`worker_offline` per target) och egna tak.

### Konfig (memaix.yaml, se `config/memaix.example.yaml`)
```yaml
kollega:
  enabled: false                 # kill switch, exakt true krävs
  owner_user: jimmy
  clients:                       # klient-id -> roll
    "<ChatGPT-klient>": web
    "<Claude Code-klient>": claude_code
    "<Codex CLI-klient>": codex_cli
  workers:                       # arbetarens service-klient -> targets
    "<claude-arbetare uuid>": [claude]
    "<codex-arbetare uuid>": [codex]
  max_open: 2                    # öppna jobb per ägare
  daily_cap: 50
  max_open_per_target: 2         # valfritt, default = max_open
  daily_cap_per_target: 50       # valfritt, default = daily_cap
```
v1-formen (`allowed_client_ids` = roll `web`, `worker_client_id` = target `claude`) gäller fortfarande. Ett id som den gamla och den nya formen är oeniga om (olika roller eller target-listor) nekas helt. **Ett id som står två gånger inom `clients:` upptäcks inte**: YAML behåller tyst sista raden,
så en klient kan aldrig vara pinnad till två roller, men en slarvig dubblett kan ge en annan roll än den du trodde (se "Kända risker"). Skriv varje klient-id exakt en gång.
**Pinna aldrig webbkopplingen (ChatGPT i webbläsaren) som `claude_code` eller `codex_cli`**: då kan indata utifrån nå `codex`, som körs med full åtkomst.
**Pinna inte `codex_cli` förrän Codex-arbetaren OCH den uppdaterade Claude-arbetaren (0.2.0) körs.** En gammal Claude-arbetare kör alltid `--prefix gpt`, delar då Claude-session med webbrollen på samma topic och tappar `context` och `mode` tyst. Från 0.2.0 väljer arbetaren sessionsprefix efter `sender_role` (`gpt` för `web`, `cdx` för `codex_cli`).

### Arbetarna (paketet `kollega-worker/`, 0.2.0)
Samma paket, ett `target` per installation (`claude` eller `codex`); två instanser får egna tjänstenamn, kataloger och hemligheter. Arbetaren hämtar `GET /api/kollega/next?target=<sitt target>` och postar svar och hjärtslag som förut.
- **Policy en gång till på arbetarsidan (fail closed).** Förutom gatewayns matris kontrollerar arbetaren att jobbets `target` är dess eget och att `sender_role` är en den tar emot: `claude`-arbetaren `web` och `codex_cli`, `codex`-arbetaren bara `claude_code`. Saknas `target`, `sender_role` eller `mode` (t.ex. en gateway utan v2), eller är något okänt, körs ingenting (felkod `wrong_target`). Gatewayn måste därför uppgraderas till v2 före arbetarna.
- **Mallar.** Arbetaren bygger prompten ur fasta mallar per `mode` (`kollega_prompts.py`, samma för båda målen). `question`, `context` och `expected_output` är data i block med slumpad gräns, aldrig instruktion. Svaret märks som underlag. Gatewayn bär fortfarande bara data.
- **Codex körs UTAN sandlåda** om användaren uttryckligen bekräftat det i `setup` (`ja` eller `--codex-full-access`), annars `read-only`. Läget ligger i arbetarens konfig och i `--check`, inte i jobbet och inte i miljön. Skälet till att webben aldrig når `codex` är policymatrisen ovan: det är den enda spärren som hindrar text utifrån från att styra en Codex med full åtkomst.
- **Felkoder** (fasta, aldrig stderr): `timeout`, `stopped`, `topic_limit`, `bad_input`, `too_deep`, `wrong_target`, `claude_failed`/`codex_failed`, `claude_untrusted`/`codex_untrusted`.

### Migrering och driftsättning av v2 (ändrar schemat)
Gatewayn migrerar `/data/memaix-kollega.db` på plats vid start (nya kolumner, nytt idempotensindex, ny tabell `kollega_worker_seen`; idempotent). Jobb som fanns vid uppgraderingen (v1-rader) saknar klient och roll:
ingen kan läsa dem och ingen arbetare får dem, de förfaller som vanligt. Liveness-raden från v1 läses inte längre; arbetaren markeras levande vid sin första poll efter uppgraderingen.
Konfig utan `clients`/`workers` fungerar som förut (v1-formen). Migreringen körs vid gatewayns start även när funktionen är avstängd, så den kräver Jimmys ja före driftsättning.
Rekommenderad ordning: stäng av `kollega.enabled` först (öppna jobb ogiltigförklaras), kopiera `/data/memaix-kollega.db` som säkerhetskopia, driftsätt, slå på igen.
**Återställning till v1-imagen är inte gratis:** v1 återskapar det unika idempotensindexet per ägare, och det misslyckas (`UNIQUE constraint failed`) så snart två klienter använt samma nyckel i en v2-databas;
v1-koden ignorerar dessutom `target`. Återställ därför säkerhetskopian av databasfilen (eller radera filen, vilket kräver Jimmys ja) när du går tillbaka, och håll `kollega.enabled: false` tills det är gjort.
Övriga beteendeändringar mot v1: köad-TTL 300 till 1200 s, resultat är begränsade till den klient som köade jobbet, en ägare utan pinnad klient ser `denied` i stället för `disabled`,
en oconfigurerad arbetare får 403 i stället för 503, och notisen i svaret är omformulerad.

## Spärrar (alla ska vara sanna samtidigt)
- `memaix.yaml kollega.enabled` är exakt `true` (läses vid varje anrop; `false` stänger alla fyra vägar och ogiltigförklarar öppna jobb).
- Exakt en ägare: `kollega.owner_user`, med explicit `owner`-grant på projektet `kollega` (admin räcker inte).
- Exakt de klienter som står i `kollega.clients` (eller v1-listan `allowed_client_ids`) **eller som ägaren godkänt i webbgränssnittet** (tabellen `kollega_pins`, se Parkoppling), var och en med en pinnad roll (tom = av).
  Jämförs mot klient-id i den verifierade token. Är de två källorna oeniga om ett id nekas det.
- Arbetaren: en service-klient, `kollega.worker_client_id`, vars `tools` bara är `kollega_worker_poll`/`kollega_worker_answer`,
  vars `projects` bara är `kollega`, som agerar som en icke-admin med `collaborator`.
- Tak: 2 öppna jobb, 50 jobb per dygn (konfigurerbart, och tak per target), ett jobb åt gången per target hos arbetaren, 16 KB svar.
  Hastighet: en pinnad klient har bara egna hinkar (`kollega_ask` 6 per minut och 40 per timme, `kollega_result` 30 per minut utan timtak, eftersom klienten pollar efter svar). Opinnade klienter har samma egna hinkar och delar dessutom en snäv
  gemensam hink per användare (20 per minut, 120 per timme), så ingen mängd registrerade främlingar kan låsa ute en pinnad klient.
- Rensning: frågetext, `context`, `expected_output` och svar rensas 1 h efter slutstatus (de tre första direkt vid svar, utgång och kill switch), metadata efter 7 dagar, väntande klienter efter 7 dagar utan anrop (bakgrundsloop, varje minut).

## Serverns engångssteg med ett kommando: `scripts/kollega-setup.py` (skiva S4)
`make kollega-setup ARGS="--owner jimmy --dry-run"` (eller `python3 scripts/kollega-setup.py ...`) ersätter steg 4-6 i checklistan nedan. Körs i Memaix-katalogen på servern. `--dry-run` visar en diff och rör varken Hydra eller filerna.
1. Skapar arbetarens Hydra-klient med `docker compose exec -T hydra hydra create oauth2-client` (`client_credentials`, token-livslängd 10 min, audience = gatewayns adress med och utan avslutande snedstreck, `client_secret_basic`).
   **Hydra genererar hemligheten.** Skriptet läser den ur Hydras JSON-svar och skriver den till en fil med rättigheter 600 (standard `./kollega-worker-<target>.secret`, skapas med `O_EXCL`, skrivs aldrig över).
   Hemligheten visas aldrig i terminalen, ligger aldrig i argv, i konfigfilerna eller i någon logg.
2. Lägger i `config/acl.yaml`: projektet `kollega`, användaren `kollega-worker` (bara `collaborator`, inget lösenord), service-klienten (bara de två arbetarverktygen, bara projektet `kollega`) och ägarens uttryckliga `owner`-grant.
3. Lägger sektionen `kollega:` i `config/memaix.yaml` med **`enabled: false`**, `owner_user` och arbetaren i `workers` (inga `clients:`, de godkänns via parkoppling). En befintlig `enabled`-flagga rörs aldrig.
4. Skriver ut kommandot för arbetsmaskinen (`kollega-worker setup --base-url ... --client-id ... --audience ... --secret-stdin < hemlighetsfilen`), att gatewayn ska startas om (görs **inte** av skriptet) och hur reläet slås på.
Idempotent: det som redan finns lämnas orört, och en arbetare som redan står i `kollega.workers` för targetet ger ingen ny Hydra-klient och ingen ny hemlighetsfil. Ett motstridigt befintligt värde (t.ex. användaren `kollega-worker` med annan roll, annan `owner_user`) stoppar körningen **före** Hydra och före alla ändringar.
Filerna redigeras som text (kommentarer och layout bevaras), resultatet läses om och måste vara exakt "gamla data + våra tillägg", annars skrivs ingenting; en kopia sparas som `<fil>.bak-kollega`.
Filerna skrivs **på plats** (samma inode, samma ägare och rättigheter): `config/acl.yaml` monteras som en enskild fil i login-appen, och en ersatt fil skulle lämna den läsande den gamla för alltid. Går något fel efter att klienten skapats återställs redan skrivna filer och klienten och hemlighetsfilen tas bort igen.
Kräver PyYAML (som `bootstrap.py`). Ett andra target körs med `--target codex` (egen klient, egen hemlighetsfil).
**Inte provat mot riktig Hydra eller Docker** (testerna använder en låtsas-Hydra): flaggorna, särskilt `--client-credentials-grant-access-token-lifespan`, ska verifieras på en riktig installation före första skarpa körning.

## Driftsättning: checklista (genomförd 2026-12-13, kvar som referens vid ominstallation)
Allt nedan görs på qronkclawd eller iMacen och är driftändringar. Rör ingenting utan Jimmys ja.
1. Granskning: PR-granskning (Opus, sedan vid behov Fable), Wash verifierar i miljön (hög risk: auth, egress).
2. Deploy med funktionen AV (ingen konfig ändras): `ssh qronkclawd 'cd /srv/memaix && git pull --ff-only && docker compose build gateway && docker compose up -d gateway'`.
   Verifiera mot publik URL att `/api/kollega/next` svarar 401 utan token och att verktygen finns men nekar (`disabled`).
3. ChatGPT:s Hydra-klient-id: lämna den opinnad och låt den anropa en gång, godkänn sedan i webbgränssnittet (se Parkoppling). Alternativ för hand: `hydra list oauth2-clients` på qronkclawd och skriv `kollega.clients`.
4. (Görs av `scripts/kollega-setup.py`, se ovan.) Skapa Hydra-klient för arbetaren (client_credentials, ingen redirect, kort token-livslängd, rätt `audience`). Hemligheten läggs på iMacen i
   `~/.config/kollega/worker-secret` (rättigheter 600) eller nyckelringen (konto `kollega`, tjänst `kollega-worker`), aldrig i repo eller argv.
5. `config/acl.yaml` (ändras på servern, gitignorerad): lägg till projektet `kollega: {}`, användaren `kollega-worker` (bara `grants: {kollega: collaborator}`, inget lösenord),
   ägarens grant `kollega: owner`, och service-klienten (se `config/acl.example.yaml`). Starta om gatewayn (acl läses vid start).
6. `config/memaix.yaml`: sektionen `kollega` (se exemplet) med `enabled: true`, `owner_user`, `allowed_client_ids`, `worker_client_id`.
7. iMac: starta arbetaren som launchd-tjänsten `se.jimlov.kollega-worker` (`KOLLEGA_BASE_URL`, `KOLLEGA_CLIENT_ID` i miljön). Den vägrar starta om säkerhetsflaggorna saknas.
8. Uppdatera ChatGPT-kopplingen (verktygslistan cachas per koppling) och kör en enkel fråga hela vägen (ChatGPT, iMac, svar). Mät ChatGPT:s verktygstimeout.
   Verifiera även att Claude.ai-kopplingen under samma konto NEKAS.

## Återställning (snabbast först)
1. iMac: `touch ~/.local/state/duet/STOP` eller `launchctl bootout` på `se.jimlov.kollega-worker`.
2. Gateway: `kollega.enabled: false` i `memaix.yaml` (gäller direkt, ingen omstart; öppna jobb ogiltigförklaras).
3. Stäng en enskild klient: ta bort dess pin på sidan Kollegarelä i webbgränssnittet (eller raden i `kollega.clients`); köade jobb nekas direkt. Ta bort service-klientens rad i `acl.yaml` och `hydra delete oauth2-client <uuid>`; ta bort ChatGPT:s grant på `kollega`.
4. Tillbaka till föregående image (`docker compose` med förra taggen). Databasen är fristående och kan ligga kvar; att radera den kräver Jimmys ja.

## Öppna punkter
ChatGPT:s verktygstimeout, Claude-processens start- och svarstid, Hydras `aud` för client_credentials. Stulen arbetartoken kan hämta köade frågor
och lämna falska svar till ett claimat jobb: därför kort token-livslängd, återkallning av klienten och svar som alltid behandlas som opålitliga.

## Kända risker
- **L1, throttlade anrop fyllde auditen utan tak: ÅTGÄRDAT i v2.** Hastighetskontrollen sker nu i verktygsfunktionerna före `_audited`, så ett strypt anrop skriver ingen auditrad.
  Öppen klientregistrering låter en angripare multiplicera hinkarna, så opinnade klienter delar en snäv gemensam hink per användare (20/min, 120/h) och pinnade klienter har bara egna hinkar (en tidigare gemensam hink på 90/min över alla klienter var i sig en DoS-yta mot de pinnade, och är borta).
  Kvar: ett anrop som passerar strypningen men nekas skriver en auditrad. Per pinnad klient och timme är det högst 40 anrop (`kollega_ask`) och för `kollega_result` högst 30 per minut, och för alla opinnade klienter tillsammans högst 120 per timme.
- **L5, disabled avslöjades före identitetskontroll: ÅTGÄRDAT i v2.** Identiteten kontrolleras först, både på MCP-vägen och på arbetarvägarna; bara en fullt identifierad ägare (eller autentiserad arbetare) får veta att funktionen är avstängd, alla andra får samma fasta nekande. Följd: en ägare utan pinnad klient ser `denied`, inte `disabled`.
- **L7, en köad fråga kunde löpa ut: ÅTGÄRDAT genom tid och kanaler.** Köad-TTL är nu 1200 s (hård deadline 1080 s + 120 s marginal), så ett jobb som väntar på ett upptaget jobb av samma target hinner få sin tur; target-kanalerna blockerar inte varandra.
  Arbetarens lease är oförändrad: 120 s, förnyas av hjärtslag, aldrig förbi den hårda deadlinen räknad från hämtningen. Ett jobb som ändå väntar längre blir synligt `expired`, aldrig tyst borta.
- **L8, hastighetsbegränsaren ligger i minnet: DOKUMENTERAD, inte ändrad.** Den nollställs vid varje deploy eller omstart. De hårda taken (öppna jobb, dygnstak, per target, trådar) ligger i SQLite och överlever.
  Vill man ha strypningen över omstarter: `MEMAIX_RATELIMIT_BACKEND=sqlite` (gatewayns delade backend, se `safety/rate_limit.py`).
- **Ny i v2, `codex` med full åtkomst.** Spärren mot att webbindata styr `codex` är policymatrisen ovan; den gäller bara så länge klientpinningen i konfigen stämmer. Pinna aldrig webbkopplingen (ChatGPT i webbläsaren) som `claude_code` eller `codex_cli`.
- **Dubblettnyckel i YAML (`clients:`) upptäcks inte.** YAML tar sista raden tyst, så två rader för samma klient-id ger den sista rollen, inte ett nekande. Följden är att en klient aldrig kan få två roller, men en felskriven dubblett kan ge en annan roll än avsett.
  Åtgärd nu: skriv varje id en gång och läs igenom `clients:` vid varje ändring. En strikt kontroll kräver en egen YAML-laddare för `memaix.yaml` (eller en omläsning av filen i `policy.load_config`) och ändrar hur hela konfigen läses, så den är inte gjord här.
- **`expected_output`** rensas nu tillsammans med frågan och `context` (efter svar, utgång och kill switch), inte först när raden raderas efter 7 dygn.
- **`claude` ligger under nvm.** Launchd har inte nvm i PATH, så arbetarens launchd-plist MÅSTE sätta `PATH` så att `claude` hittas, annars startar arbetaren men varje körning faller.
