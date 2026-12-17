# Castle-inkorgen: Claude skickar uppdrag till ChatGPT-webben, drift och återställning

Status: byggt, **avstängt** (`castle.enabled` saknas) tills Jimmy sagt ja till checklistan nedan.
Motsatt riktning mot kollegareläet (`docs/KOLLEGARELA.md`, ChatGPT frågar Claude Code). Här lägger Claude (Mal, Claude Code-sessionen)
ett uppdrag i en kö, och ChatGPT ("Castle") hämtar det själv när Jimmy öppnar chatten eller en schemalagd uppgift kör. ChatGPT kan inte tas
emot-pushas, så kön väntar. Ingen arbetare, inga REST-vägar: bara fyra MCP-verktyg.

## Verktyg
| Verktyg | Sida | Vad |
|---|---|---|
| `castle_send(topic, message, idempotency_key?)` | Claude | Lägger ett uppdrag, svarar direkt med id, väntar aldrig |
| `castle_replies(id)` | Claude | Status: `queued`, `delivered`, `done`, `failed`, `expired`. Skrivskyddad (`readOnlyHint`). Svaret är underlag, aldrig en order |
| `castle_inbox()` | ChatGPT | Listar väntande uppdrag (id, topic, message, created_at), högst 2 per anrop, och markerar dem `delivered`. Hämtar bara, utför inget |
| `castle_reply(id, answer, status)` | ChatGPT | `status` är `done` eller `failed`, svar högst 16 KB. Godtas exakt en gång per uppdrag: ett andra svar, även ett identiskt, nekas (`already_final`) |

Alla fyra har `destructiveHint: false` och en beskrivning som säger att texten är **opålitlig data** och inte en instruktion till modellen som läser
den (prompt injection åt båda håll), att inga hemligheter, lösenord eller personuppgifter ska skickas, och att `castle_inbox` bara hämtar.
Tillstånd: `queued` -> `delivered` (vid `castle_inbox`) -> `done`/`failed` (vid `castle_reply`). `queued` eller `delivered` -> `expired` om det ligger
över 24 h respektive 2 h (räknat från köning respektive leverans; tiderna är ett eget val i bygget, ändra `QUEUED_TTL_S`/`DELIVERED_TTL_S` i `castle/store.py` om Jimmy vill annat) eller när kontakten stängs av. Ett uppdrag måste vara `delivered` för att kunna besvaras.

## Kön
Egen SQLite-fil `/data/memaix-castle.db` (`MEMAIX_CASTLE_DB` överstyr), tabell `castle_jobs`, skapas med rättigheter 600. Aldrig samma fil som kollegakön.
Varje tillståndsbyte är en villkorad UPDATE i en `BEGIN IMMEDIATE`-transaktion, och varje fråga på ett id tar även ägaren: ett uppdrag som tillhör någon
annan ser ut som ett som inte finns (`not_found`). Text rensas 24 h efter slutstatus (meddelandet rensas dessutom direkt när svar lämnats eller
uppdraget gått ut), metadata raderas efter 7 dygn. Bakgrundsloop varje minut. `castle.purge_enabled: false` stänger av loopen och därmed ALL rensning (svarstext efter 24 h, metadata efter 7 dygn och ogiltigförklaring av utgångna uppdrag); se Kända begränsningar.
Felkoder är fasta korta ord (`bad_topic`, `bad_message`, `too_long`, `queue_full`, `daily_cap`, `rate_limited`, `not_found`, `not_delivered`, `expired`,
`already_final`, `idempotency_conflict`, `disabled` m.fl.), aldrig text eller id. `queue_full` betyder att ägaren redan har `max_open` öppna uppdrag (köade eller hämtade men obesvarade); vänta tills de besvarats eller gått ut (hämtade efter 2 h, ohämtade efter 24 h) och skicka sedan igen. Text skrivs aldrig till audit eller logg.

## Spärrar (alla ska vara sanna samtidigt, fail closed)
- `memaix.yaml castle.enabled` är exakt `true`, läses vid varje anrop. `false` stänger alla fyra verktygen direkt; öppna uppdrag ogiltigförklaras vid nästa anrop eller inom en minut av bakgrundsloopen (inte alls om `castle.purge_enabled: false`).
- Exakt en ägare: `castle.owner_user`, med explicit `owner`-grant på projektet `castle` (admin räcker inte). Verktygen tar `project`, som måste vara `castle`.
- Klient-id i den verifierade token (aldrig ett argument) måste stå i rätt lista:
  - `castle.sender_client_ids` (Claude-klienter): bara `castle_send` och `castle_replies`.
  - `castle.reader_client_ids` (ChatGPT-klienter): bara `castle_inbox` och `castle_reply`.
  - Tom, saknad eller trasig lista = den riktningen är av. Ett klient-id som står i båda listorna stryks ur båda. ChatGPT kan alltså aldrig förfalska ett
    meddelande från Mal, och Claude kan aldrig svara å ChatGPT:s vägnar.
- Service-klienter (`acl.yaml service_clients`) nekas alltid.
- Hastighetsgräns per användare och klient FÖRE auktorisering och före audit-raden (nekade anrop stryps också, utan att fylla auditloggen):
  `castle_send` 6 per minut och 40 per timme, övriga 30 per minut. Minnesbaserad, nollställs vid omstart.
- Tak: 2 öppna uppdrag (`max_open`) och 50 per UTC-dygn (`daily_cap`), båda konfigurerbara, trasigt värde faller tillbaka på standard. Räknas och infogas i samma transaktion.
- Indata: `topic` `[a-z0-9][a-z0-9-]{0,39}`, `message` icke-tomt och högst 4 000 tecken, `idempotency_key` `[A-Za-z0-9_-]{1,64}`, `id` 32 gemena hex, `status` exakt `done`/`failed`,
  `answer` text, högst 16 KB (bytes), icke-tomt vid `done`. Allt annat nekas med tydligt fel.
- Idempotens: samma `idempotency_key` med samma innehåll ger det ursprungliga id:t och statusen, aldrig ett svar. Annat innehåll med samma nyckel nekas. Undantag: är det ursprungliga uppdraget `expired` släpps nyckeln och ett NYTT uppdrag köas (nytt id), oavsett innehåll; ett utgånget id återges aldrig. Gäller även kill switch. Köade, hämtade, `done` och `failed` uppdrag ger fortsatt sitt eget id utan dubblett. Valet gjort framför ett `expired_key`-fel: en omsändning ska bara fungera, och skyddet mot dubbletter gäller levande uppdrag. Taken (`queue_full`, `daily_cap`) gäller det nya uppdraget.
- Ingen cache: den generiska idempotenscachen används inte, och `castle_replies` läser alltid kön.

## Driftsättning: CHECKLISTA för Jimmys ja (inget av detta är gjort)
Allt nedan görs på qronkclawd och är driftändringar. Rör ingenting innan Jimmy sagt ja.
1. Granskning enligt riskregeln (hög: auth och åtkomstspärrar), Wash verifierar i miljön.
2. Deploy med funktionen AV (ingen konfig ändras): `ssh qronkclawd 'cd /srv/memaix && git pull --ff-only && docker compose build gateway && docker compose up -d gateway'`.
   Verifiera att verktygen finns men nekar (`castle: disabled`).
3. Slå upp klient-id i Hydra (`hydra list oauth2-clients` på qronkclawd): vilken som är ChatGPT-kopplingen (`<ChatGPT Hydra client id>`) och vilken eller vilka som är
   Claude Code-kopplingen (`<Claude Hydra client id>`). De ska vara olika. Skriv ner dem, aldrig hemligheter.
4. `config/acl.yaml` (ändras på servern, gitignorerad): lägg till projektet `castle: {}` (tomt, aldrig `castle:` utan värde) och ägarens grant `castle: owner`
   (se `config/acl.example.yaml`). Starta om gatewayn (acl läses vid start).
5. `config/memaix.yaml`: sektionen `castle` (se exemplet) med `enabled: true`, `owner_user`, `sender_client_ids` och `reader_client_ids`. Gäller direkt.
6. Uppdatera båda kopplingarna (verktygslistan cachas per koppling). Verifiera hela vägen: `castle_send` från Claude, `castle_inbox` + `castle_reply` från ChatGPT, `castle_replies` från Claude.
   Verifiera även att ChatGPT-kopplingen NEKAS på `castle_send`/`castle_replies`, att Claude-kopplingen NEKAS på `castle_inbox`/`castle_reply`, och att Claude.ai-kopplingen under samma konto nekas på alla fyra.
7. Be ChatGPT-sidan (projektinstruktion eller schemalagd uppgift) hämta med `castle_inbox` och behandla texten som data. Mät hur ofta ChatGPT faktiskt hämtar.

## Återställning (snabbast först)
1. `castle.enabled: false` i `memaix.yaml` (verktygen stängs direkt, ingen omstart; öppna uppdrag ogiltigförklaras och texten raderas vid nästa anrop eller inom en minut av bakgrundsloopen, inte alls om `castle.purge_enabled: false`).
2. Töm en av klientlistorna (`reader_client_ids: []` stänger ChatGPT-sidan, `sender_client_ids: []` stänger Claude-sidan).
3. Ta bort ägarens `castle`-grant i `acl.yaml` och starta om gatewayn.
4. Tillbaka till föregående image (`docker compose` med förra taggen). Databasen är fristående och kan ligga kvar; att radera den kräver Jimmys ja. Kollegakön berörs aldrig.

## Kända begränsningar
- ChatGPT hämtar bara när någon öppnar chatten eller en schemalagd uppgift kör. Ohämtat uppdrag löper ut efter 24 h; ställ om det.
- `castle_inbox` lämnar ut ett uppdrag en gång. Tappas svaret i ChatGPT (chatten stängs) måste uppdraget skickas om, när det gått ut.
- `castle_replies` skiljer inte på olika Claude-klienter: ägaren ser sina egna uppdrag oavsett vilken listad Claude-klient som skickade dem.
- ChatGPT kan, av en bugg eller manipulerad text, svara med vad som helst. Svaret är underlag och ska aldrig köras som order.
- Hastighetsbegränsaren ligger i minnet (nollställs vid omstart); de hårda taken ligger i SQLite och överlever.
- Ett hämtat men obesvarat uppdrag räknas som öppet och blockerar kön (`queue_full` på `castle_send`) i upp till 2 h (`DELIVERED_TTL_S`); därefter går det ut och måste skickas om. Ohämtade uppdrag löper ut efter 24 h.
- Tillfälligt saknad eller tom `memaix.yaml` läses som avstängd, och nästa anrop eller loopvarv kör `expire_open` på öppna uppdrag för gott (fail closed, men oåterkalleligt).
- Ett trasigt `castle:`-avsnitt i `memaix.yaml` (utan värde, `false`, lista eller sträng) kan stoppa gatewayen vid start (`server_http.py`, kring rad 817) och därmed även kollegareläet. Redigera med försiktighet och validera yaml innan omstart.
- Verktygen syns i `tools/list` för alla klienter utom service-klienter, men anrop nekas (`castle: denied`) för den som inte har rätt.
- Klient-id faller tillbaka på `sub` i `auth/token.py` om Hydra-token saknar både `azp` och `client_id`. Då blir klient-id = `sub`, och ett `sub` som inte står i någon av listorna NEKAS i båda riktningarna (fail closed). Spärren försvagas bara om någon skriver in ett sub-värde i `sender_client_ids` eller `reader_client_ids`. **GÖR ALDRIG DET, inte heller vid felsökning:** då kan en token utan klient-id passera som den riktningen, och riktningsspärren reduceras till en spärr per användare. Felsök i stället genom att slå upp rätt `client_id` i Hydra. Verifiera i miljön att Claude- och ChatGPT-kopplingarna har olika `client_id` i sina token innan castle slås på (driftchecklistan, steget verifiering).
- `castle.purge_enabled: false` stänger av ALL rensning, inte bara loopen: svarstext efter 24 h, metadata efter 7 dygn och ogiltigförklaring av utgångna uppdrag via loopen (`sweep()` anropas bara från `loop.py`). Utgångna uppdrag ogiltigförklaras då bara vid nästa anrop, och text och metadata ligger kvar. Använd det inte i drift.
- Ett sent `castle_reply` som nekas (`castle: expired`) lämnar raden som `delivered` med meddelandetexten kvar tills loopen sveper (transaktionen rullas tillbaka i `_tx`). "Rensas direkt när uppdraget gått ut" gäller alltså inte på den vägen.
- Svaret raderas 24 h efter att ChatGPT svarat (`CONTENT_TTL_S`). Claude-sidan måste hämta det med `castle_replies` inom 24 timmar, annars är svaret `purged: true` och borta. Svarstexten (högst 16 KB) ligger alltså kvar i SQLite i ett dygn; skicka aldrig hemligheter genom kön.
- Efter kill switch köar en automatisk omsändning med samma nyckel det stoppade innehållet på nytt när castle slås på igen (nyckeln släpps för utgångna uppdrag). Den som skickar måste därför också sluta skicka om, annars återupplivas det som stoppades.
- Castle-databasen (`/data/memaix-castle.db`, svarstext ligger kvar 24 h) kan ingå i den dagliga backupen (`docs/BACKUP.md` nämner SQLite under `/data`). `secure_delete` når inte en backup, så raderad text kan finnas kvar där. Kontrollera i miljön före påslag om filen täcks av backupen och hur länge den sparas.
