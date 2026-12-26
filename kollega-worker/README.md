<!-- SPDX-License-Identifier: AGPL-3.0-or-later -->
# kollega-worker

Svenska först, English below.

## Svenska

### Vad det är
En liten arbetare som körs på din egen dator eller server. Den hämtar frågor som ChatGPT har lagt i kön på din Memaix-gateway
(funktionen "kollegarelä", se `docs/KOLLEGARELA.md`), ställer dem till Claude Code (`claude -p`) och skickar tillbaka svaret.
En fråga i taget. Svaret är underlag, aldrig en order.

Arbetaren är en enda Python-fil (`kollega_worker.py`) plus ett hjälpskript (`ask_claude.py`), bara standardbiblioteket, Python 3.9 eller nyare.

### Krav
- macOS eller Linux (Linux med `systemd --user`). Windows stöds inte.
- Claude Code installerat och **inloggat** med ditt eget konto (kör `claude` en gång och logga in). Vi hanterar aldrig din inloggning.
- En körande Memaix-gateway med kollegarelä påslaget och en Hydra-klient (client_credentials) för arbetaren. Det steget är manuellt än så länge:
  se punkt 3-6 i driftchecklistan i `docs/KOLLEGARELA.md`. Du behöver gatewayns bas-URL, klient-id och klienthemlighet.

### Installation
1. Hämta repot och gå till katalogen: `cd memaix/kollega-worker`. Filerna får inte vara skrivbara för andra (arbetaren vägrar annars).
2. Kör `./kollega-worker setup` (eller `python3 -I kollega_worker.py setup`). Guiden:
   1. kontrollerar Python-versionen och OS,
   2. letar efter `claude` (PATH, nvm, volta, fnm, asdf, homebrew och andra vanliga platser) och bekräftar med `claude --version` i en minimal miljö,
   3. frågar efter bas-URL (måste vara https), klient-id, **audience** (`aud` som gatewayn kräver i token; standard är bas-URL) och hemlighet (hemligheten skrivs utan eko). Vid omkörning bevaras audience och token-adress ur den befintliga konfigen; `--audience`, `--token-url`, `KOLLEGA_AUDIENCE` och `KOLLEGA_TOKEN_URL` går också att använda,
   4. skriver hemlighetsfilen (rättigheter 600), konfigen och en markörfil i tillståndskatalogen (utan den raderar `uninstall --purge` ingenting),
   5. kör `--check` innan något startas; misslyckas den avbryts setup,
   6. skriver tjänsten och startar den (Linux: `enable` följt av `restart`, så att en redan körande tjänst läser den nya konfigen/hemligheten).
3. **macOS:** en launchd-tjänst `org.memaix.kollega-worker` läggs i `~/Library/LaunchAgents`.
   **Linux:** en enhet `kollega-worker.service` läggs i `~/.config/systemd/user`. För att den ska köra även när du inte är inloggad, kör själv `sudo loginctl enable-linger "$USER"` (guiden skriver ut samma råd men kör det inte).
4. Kontrollera när som helst med `./kollega-worker --check` (se nedan).

Filer: konfig `~/.config/kollega-worker/config.json`, hemlighet `~/.config/kollega-worker/secret`, tillstånd och arbetskatalog `~/.local/state/kollega-worker/` (följer `XDG_CONFIG_HOME`/`XDG_STATE_HOME`).
Konfigen innehåller bara sökvägen till hemlighetsfilen, aldrig hemligheten. Miljövariabler `KOLLEGA_BASE_URL`, `KOLLEGA_CLIENT_ID`, `KOLLEGA_SECRET_FILE`, `KOLLEGA_STATE_DIR`, `KOLLEGA_CLAUDE_BIN`, `KOLLEGA_TOKEN_URL`, `KOLLEGA_AUDIENCE` och `KOLLEGA_CONFIG` åsidosätter filen.

### Kommandon
- `kollega-worker setup` guiden. Flaggor: `--claude-bin`, `--base-url`, `--client-id`, `--audience`, `--token-url`, `--secret-stdin` (läser hemligheten som en rad på stdin; kräver de två andra som flaggor), `--no-start`.
- `kollega-worker --check` (alias `check`): konfig, att `ask_claude.py` har säkerhetsflaggorna, privata kataloger, hemlighetsfilens rättigheter, att `claude --version` svarar, och ett token-utbyte mot gatewayn. Inget jobb körs. Exitkod 1 vid minsta fel.
  Token-utbytet visar att hemligheten och klient-id fungerar, **inte** att arbetaren har rätt behörighet i gatewayn; det visar först den första riktiga frågan.
- `kollega-worker stop`: kill switch. Lägger STOP-filen; inga nya frågor tas och ett pågående jobb avbryts inom ca 30 sekunder. `kollega-worker resume` tar bort den. Går konfigen inte att läsa lägger `stop` STOP i reservkatalogerna (standardkatalogen och `KOLLEGA_STATE_DIR`), skriver en varning och avslutar med kod 1, eftersom STOP då kanske inte ligger där arbetaren letar: stoppa i så fall själva tjänsten.
- `kollega-worker uninstall`: stoppar och tar bort tjänsten (misslyckas stoppet lämnas tjänstefilen kvar och kommandot slutar med fel). Konfig, hemlighet och tillstånd lämnas kvar. `uninstall --purge` tar även bort det som setup skapade, och bara det: tillståndskatalogen måste heta `kollega-worker`, ha en ren sökväg (ingen avslutande `/`, ingen symlänk i kedjan) och innehålla markörfilen; hemlighetsfilen raderas bara på standardplatsen. Annars lämnas allt kvar och det står i utskriften.

### Vad som lämnar maskinen
- Bara **utgående https** till din gateway: token-begäran (med klient-id och hemlighet i Authorization-huvud), poll efter nästa fråga, hjärtslag och svar. Arbetaren öppnar ingen port.
- Frågan körs av Claude Code, som själv pratar med Anthropic enligt din inloggning. Frågetexten går alltså dit. Det är den enda vägen frågan tar utöver din gateway.
- Claude körs **utan verktyg**: `--tools ""`, ingen MCP, inga användar- eller projektinställningar, egen tom arbetskatalog. Eftersom `--tools ""` ensamt inte stoppar att Claude Code expanderar `@/sökväg` i frågan, eller kör en fråga som börjar med `/` som kommando, stängs även det: `CLAUDE_CODE_DISABLE_ATTACHMENTS=1`, `--disable-slash-commands` och `--settings` som nekar Read. Claude kan inte läsa filer, köra kommandon eller nå nätet via verktyg. Svaret klipps till 16 KB.

### Säkerhetsspärrar (alla ska vara sanna, annars körs inget)
Vägrar starta utan `--no-tools`/`-I`/egen cwd/eget prefix (kontrolleras både vid start och före varje körning) · `ask_claude.py` måste ha flaggorna (inklusive spärrarna mot `@`-filexpansion och snedstrecksfrågor) och får inte vara skrivbar för andra ·
hemlighet bara ur fil 600 (ägd av dig, ingen symlänk; på macOS även nyckelringen om filen saknas), aldrig argv/miljö/logg · konfigfil och claude-binär ägda av dig och ej skrivbara för andra, och varje katalog i binärens kedja (och varje post i tjänstens PATH) ägd av dig eller root och ej skrivbar för andra; kontrolleras före VARJE jobb och binären måste vara densamma som vid start (efter en uppdatering av Claude Code: starta om tjänsten) ·
gatewayn nås utan att följa omdirigeringar (en 3xx är ett fel) och utan proxy ur miljön ·
miljön som Claude ärver är en allowlist (PATH, HOME, språk/tid och inloggningens platsvariabler; aldrig `NODE_OPTIONS`, `LD_PRELOAD`, `DYLD_*`, `ANTHROPIC_BASE_URL`, proxyvariabler, nyckel/token/hemlighet eller `KOLLEGA_*`) · ett jobb i taget · fasta felkoder (stderr från Claude skickas aldrig vidare) · STOP-fil · atomiska skrivningar.
Trasig eller saknad indata ger alltid nekat, aldrig tillåtet.

### Felsökning
- **`claude_untrusted`:** en säkerhetskontroll föll före jobbet (en katalog i claude-kedjan har blivit skrivbar för andra, binären har bytts/uppdaterats, eller `ask_claude.py` saknar flaggor). Rätta rättigheterna eller starta om tjänsten efter en uppdatering. **Intel-Mac:** Homebrew-katalogen `/usr/local/bin` är ofta skrivbar för gruppen `admin` och godtas därför inte; installera/länka claude i en katalog som bara du kan skriva i, eller ange `--claude-bin`.
- **`claude_failed` på varje fråga / "saknas node i PATH":** under nvm är `claude` ett node-skript och launchd/systemd har inte din shells PATH. Setup lägger katalogen där `claude` hittades (och node) först i tjänstens PATH. Kör `kollega-worker setup` igen om du bytt node-version, eller sätt `path` i `config.json`. Logga in i Claude Code (`claude`) om du inte gjort det.
- **429 / `topic_limit`:** gatewayn har tak (öppna jobb, per minut, per dygn). Vänta eller höj taken i gatewayns konfig. `topic_limit` betyder att ett ämne nått 8 anrop; starta ett nytt ämne.
- **`timeout`:** Claude svarade inte inom 900 sekunder (processen avbryts). Kortare frågor, eller kontrollera `claude` manuellt.
- **Inget händer:** kör `--check`; kolla att STOP inte ligger kvar (`resume`); loggar: macOS `~/.local/state/kollega-worker/worker.err.log`, Linux `journalctl --user -u kollega-worker`.
- **"vägrar starta: ..."**: meddelandet säger vilken spärr som föll (rättigheter, saknad fil, http i stället för https).

### Kända gränser
- Verifierat bara i automattester (offline, med låtsas-`claude` och låtsas-tjänstehanterare). **Riktig launchd, riktig systemd och riktig Linux är inte provade än**, och inte heller en körning mot en riktig gateway i den här paketeringen.
- Arbetaren pausar inte tjänsten själv när Claude inte är inloggad; frågorna får då `claude_failed`.
- Claude Code sparar sessionsavskrifter under `~/.claude/projects/`; arbetaren rensar sina egna efter 1 timme, men platsen följer `CLAUDE_CONFIG_DIR` bara om tjänsten själv har den variabeln (det har den inte som standard).
- Gatewaysidan (Hydra-klient, `acl.yaml`, `memaix.yaml`, pinning av ChatGPT-klienten) är fortfarande manuell, och gatewayns kända risker L1, L5, L7, L8 i `docs/KOLLEGARELA.md` är ännu inte åtgärdade.
- Användarvillkor hos Anthropic/OpenAI för automatiserad användning av CLI på en prenumeration är inte utredda här; kontrollera dem själv.

## English

### What it is
A small worker you run on your own machine or server. It fetches questions ChatGPT has queued on your Memaix gateway (the "kollega relay", see
`docs/KOLLEGARELA.md`), asks Claude Code (`claude -p`), and posts the answer back. One question at a time. The answer is input, never an order.
One Python file (`kollega_worker.py`) plus a helper (`ask_claude.py`), standard library only, Python 3.9+.

### Requirements
- macOS or Linux (with `systemd --user`). Windows is not supported.
- Claude Code installed and **logged in** with your own account (run `claude` once). We never touch your login.
- A running Memaix gateway with the kollega relay enabled and a Hydra client (client_credentials) for the worker. That part is still manual: see steps 3-6 of the checklist in `docs/KOLLEGARELA.md`. You need the gateway base URL, client id and client secret.

### Install
1. Clone the repo, `cd memaix/kollega-worker`. The files must not be writable by others (the worker refuses otherwise).
2. Run `./kollega-worker setup` (or `python3 -I kollega_worker.py setup`). It checks Python/OS, finds `claude` (PATH, nvm, volta, fnm, asdf, homebrew, other usual places) and confirms with `claude --version` in a minimal environment, asks for base URL (https only), client id and secret (no echo), writes the secret file (mode 600) and the config, runs `--check` **before** starting anything (setup aborts if it fails), then writes and starts the service.
3. macOS: launchd agent `org.memaix.kollega-worker` in `~/Library/LaunchAgents`. Linux: unit `kollega-worker.service` in `~/.config/systemd/user`; to keep it running when you are logged out run `sudo loginctl enable-linger "$USER"` yourself (setup prints this but does not run it).

Files: config `~/.config/kollega-worker/config.json`, secret `~/.config/kollega-worker/secret`, state and sandbox `~/.local/state/kollega-worker/`. The config holds only the path to the secret file.

### Commands
`setup` (flags `--claude-bin --base-url --client-id --secret-stdin --no-start`), `--check` (nothing is run; exit code 1 on any failure; the token exchange proves the credentials, not the gateway-side permissions), `stop` (kill switch: STOP file, running job aborted within ~30 s) and `resume`, `uninstall` (`--purge` also removes config, secret and state).

### What leaves the machine
Only outbound HTTPS to your gateway (token request, poll, heartbeat, answer); no listening port. The question text is run by Claude Code, which talks to Anthropic under your login. Claude runs **without tools** (`--tools ""`, no MCP, no settings, own empty working directory), so it cannot read files, run commands or reach the network through tools. Answers are clipped to 16 KB.

### Troubleshooting
nvm: `claude` is a node script and launchd/systemd lack your shell PATH; setup puts the directory where `claude` was found (plus node) first in the service PATH, re-run `setup` after changing node version. 429/`topic_limit`: gateway limits, or a topic reached 8 calls. `timeout`: no answer within 900 s. Nothing happens: run `--check`, make sure no STOP file exists (`resume`), read the logs (macOS `worker.err.log`, Linux `journalctl --user -u kollega-worker`).

### Known limits
Only tested by offline automated tests (fake `claude`, fake service manager). **Real launchd, real systemd and real Linux have not been tried**, nor a run against a real gateway with this packaging. Gateway-side setup is still manual and the known gateway risks L1, L5, L7, L8 are not fixed yet. Provider terms of use for automated CLI use on a subscription have not been reviewed here; check them yourself.

## Licens / License
AGPL-3.0-or-later.
