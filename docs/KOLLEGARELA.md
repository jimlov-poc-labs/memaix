# Kollegarelä: ChatGPT frågar Claude Code, drift och återställning

Status: **på och i drift sedan 2026-12-13.** Arbetaren på iMacen körs som launchd-tjänst `se.jimlov.kollega-worker`, och ChatGPT-klienten är pinnad i `kollega.allowed_client_ids`. Motsatt riktning (Claude till ChatGPT) är en separat kö, se `docs/CASTLE-INBOX.md`. Design och granskning:
`~/tools/duet/docs/kollegarela-design.md` och `kollegarela-granskning-2026-12-13.md` (granskningen har företräde).

## Vad det är
Två MCP-verktyg för ChatGPT, `kollega_ask` (lägger frågan i kön och svarar direkt med ett jobb-id, väntar aldrig) och
`kollega_result(id)`. Frågan hämtas av en arbetare på iMacen via två REST-vägar, `GET /api/kollega/next` (long-poll) och
`POST /api/kollega/answer/{id}` (svar, eller `status: "working"` som hjärtslag). Arbetaren är medvetet **inte** ett MCP-verktyg,
så ChatGPT kan aldrig förfalska ett svar. Kön är en egen SQLite-fil, `/data/memaix-kollega.db` (rättigheter 600).
Svaret är underlag, aldrig en order. Webbvägen kör Claude helt utan verktyg (`ask_claude.py --no-tools`).

## Spärrar (alla ska vara sanna samtidigt)
- `memaix.yaml kollega.enabled` är exakt `true` (läses vid varje anrop; `false` stänger alla fyra vägar och ogiltigförklarar öppna jobb).
- Exakt en ägare: `kollega.owner_user`, med explicit `owner`-grant på projektet `kollega` (admin räcker inte).
- Exakt de klienter som står i `kollega.allowed_client_ids` (tom lista = av). Jämförs mot klient-id i den verifierade token.
- Arbetaren: en service-klient, `kollega.worker_client_id`, vars `tools` bara är `kollega_worker_poll`/`kollega_worker_answer`,
  vars `projects` bara är `kollega`, som agerar som en icke-admin med `collaborator`.
- Tak: 2 öppna jobb, 50 jobb per dygn (konfigurerbart), 6 frågor per minut och 40 per timme, ett jobb åt gången hos arbetaren, 16 KB svar.
- Rensning: frågetext och svar rensas 1 h efter slutstatus, metadata efter 7 dagar (bakgrundsloop, varje minut).

## Driftsättning: checklista (genomförd 2026-12-13, kvar som referens vid ominstallation)
Allt nedan görs på qronkclawd eller iMacen och är driftändringar. Rör ingenting utan Jimmys ja.
1. Granskning: PR-granskning (Opus, sedan vid behov Fable), Wash verifierar i miljön (hög risk: auth, egress).
2. Deploy med funktionen AV (ingen konfig ändras): `ssh qronkclawd 'cd /srv/memaix && git pull --ff-only && docker compose build gateway && docker compose up -d gateway'`.
   Verifiera mot publik URL att `/api/kollega/next` svarar 401 utan token och att verktygen finns men nekar (`disabled`).
3. ChatGPT:s Hydra-klient-id: slå upp (`hydra list oauth2-clients` på qronkclawd) och notera exakt vilken som är ChatGPT-kopplingen.
4. Skapa Hydra-klient för arbetaren (client_credentials, ingen redirect, kort token-livslängd, rätt `audience`). Hemligheten läggs på iMacen i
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
3. Ta bort service-klientens rad i `acl.yaml` och `hydra delete oauth2-client <uuid>`; ta bort ChatGPT:s grant på `kollega`.
4. Tillbaka till föregående image (`docker compose` med förra taggen). Databasen är fristående och kan ligga kvar; att radera den kräver Jimmys ja.

## Öppna punkter
ChatGPT:s verktygstimeout, Claude-processens start- och svarstid, Hydras `aud` för client_credentials. Stulen arbetartoken kan hämta köade frågor
och lämna falska svar till ett claimat jobb: därför kort token-livslängd, återkallning av klienten och svar som alltid behandlas som opålitliga.

## Kända risker
- **L1, throttlade anrop skriver en auditrad var utan tak.** Strypta anrop skriver en auditrad var och har inget tak; en angripare med giltig token kan fylla auditloggen. Orsak: `check_rate` kastar inne i `fn` och `_audited` (server.py) loggar varje undantag. Riktig fix (egen ändring, ändrar beteende): gör hastighetskontrollen före `_audited`, som `_rl`.
- **L5, disabled avslöjas före identitetskontroll.** Omkopplaren kontrolleras före arbetarens behörighet, så en giltig token från vem som helst får 503 "disabled" när funktionen är av. Det avslöjar att funktionen finns, inget mer.
- **L7, en köad fråga kan löpa ut.** En fråga som köas medan arbetaren är upptagen med ett annat jobb kan löpa ut efter 5 minuter innan den hinner hämtas. Ställ om frågan.
- **L8, hastighetsbegränsaren ligger i minnet.** Den nollställs vid varje deploy eller omstart. De hårda taken (öppna jobb, dagstak) ligger i SQLite och överlever.
- **`claude` ligger under nvm.** Launchd har inte nvm i PATH, så arbetarens launchd-plist MÅSTE sätta `PATH` så att `claude` hittas, annars startar arbetaren men varje körning faller.
