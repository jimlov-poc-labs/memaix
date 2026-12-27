<!-- SPDX-License-Identifier: AGPL-3.0-or-later -->
# kollega-worker

Svenska först, English below.

## Svenska

### Vad det är
En liten arbetare som körs på din egen dator eller server. Den hämtar frågor som ChatGPT har lagt i kön på din Memaix-gateway
(funktionen "kollegarelä", se `docs/KOLLEGARELA.md`), ställer dem till Claude Code (`claude -p`, target `claude`) eller Codex CLI (`codex exec`, target `codex`) och skickar tillbaka svaret.
En fråga i taget. Svaret är underlag, aldrig en order.

Arbetaren är en Python-fil (`kollega_worker.py`) plus hjälpskript (`ask_claude.py`, `ask_codex.py`) och mallfilen `kollega_prompts.py`, bara standardbiblioteket, Python 3.9 eller nyare.

### Krav
- macOS eller Linux (Linux med `systemd --user`). Windows stöds inte.
- Claude Code installerat och **inloggat** med ditt eget konto (kör `claude` en gång och logga in). Vi hanterar aldrig din inloggning.
- En körande Memaix-gateway med kollegarelä påslaget och en Hydra-klient (client_credentials) för arbetaren. Serversidan görs med `make kollega-setup ARGS="--owner <användare>"` (se `docs/KOLLEGARELA.md`, ännu inte provat mot riktig Hydra); manuellt är det:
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
- `--target claude|codex` (före kommandot) väljer instans; standard `claude`.
- `kollega-worker --check` (alias `check`): konfig, att `ask_claude.py` har säkerhetsflaggorna, privata kataloger, hemlighetsfilens rättigheter, att `claude --version` svarar, och ett token-utbyte mot gatewayn. Inget jobb körs. Exitkod 1 vid minsta fel. `--check` bevisar bara att en token utfärdas, inte att ACL:en i gatewayn är rätt.
  Token-utbytet visar att hemligheten och klient-id fungerar, **inte** att arbetaren har rätt behörighet i gatewayn; det visar först den första riktiga frågan.
- `kollega-worker stop`: kill switch. Lägger STOP-filen; inga nya frågor tas och ett pågående jobb avbryts inom ca 30 sekunder. `kollega-worker resume` tar bort den. Går konfigen inte att läsa lägger `stop` STOP i reservkatalogerna (standardkatalogen och `KOLLEGA_STATE_DIR`), skriver en varning och avslutar med kod 1, eftersom STOP då kanske inte ligger där arbetaren letar: stoppa i så fall själva tjänsten.
- `kollega-worker uninstall`: stoppar och tar bort tjänsten (misslyckas stoppet lämnas tjänstefilen kvar och kommandot slutar med fel). Konfig, hemlighet och tillstånd lämnas kvar. `uninstall --purge` tar även bort det som setup skapade, och bara det: tillståndskatalogen måste heta `kollega-worker`, ha en ren sökväg (ingen avslutande `/`, ingen symlänk i kedjan) och innehålla markörfilen; hemlighetsfilen raderas bara på standardplatsen. Annars lämnas allt kvar och det står i utskriften.

### Vad som lämnar maskinen
- Bara **utgående https** till din gateway: token-begäran (med klient-id och hemlighet i Authorization-huvud), poll efter nästa fråga, hjärtslag och svar. Arbetaren öppnar ingen port.
- **Claude-arbetaren:** frågan körs av Claude Code, som själv pratar med Anthropic enligt din inloggning. Frågetexten går alltså dit. Det är den enda vägen frågan tar utöver din gateway.
- **Codex-arbetaren:** frågan körs av Codex CLI, som pratar med OpenAI enligt din inloggning. Frågetexten, och i `full`-läget alla filer Codex väljer att läsa, går alltså dit. Claude-arbetaren läser inga filer (se nedan), men Codex-arbetaren kan det.
- Claude körs **utan verktyg**: `--tools ""`, ingen MCP, inga användar- eller projektinställningar, egen tom arbetskatalog. Eftersom `--tools ""` ensamt inte stoppar att Claude Code expanderar `@/sökväg` i frågan, eller kör en fråga som börjar med `/` som kommando, stängs även det: `CLAUDE_CODE_DISABLE_ATTACHMENTS=1`, `--disable-slash-commands` och `--settings` som nekar Read. Claude kan inte läsa filer, köra kommandon eller nå nätet via verktyg. Svaret klipps till 16 KB.

### Säkerhetsspärrar (alla ska vara sanna, annars körs inget)
Vägrar starta utan `--no-tools`/`-I`/egen cwd/eget prefix (kontrolleras vid start och före varje körning) · `ask_claude.py` måste ha flaggorna (inklusive spärrarna mot `@`-filexpansion och snedstrecksfrågor) och får inte vara skrivbar för andra ·
hemlighet bara ur fil 600 (ägd av dig, ingen symlänk; på macOS även nyckelringen om filen saknas), aldrig argv/miljö/logg · konfigfil och claude-binär ägda av dig (binären får även ägas av root) och inte skrivbara för alla; binären kontrolleras vid start och i `--check` ·
gatewayn nås utan att följa omdirigeringar (en 3xx är ett fel) och utan proxy ur miljön ·
miljön som Claude ärver är din miljö minus allt som heter KEY/SECRET/TOKEN/PASSWORD/CREDENTIAL m.fl. och minus `NODE_OPTIONS`, `LD_PRELOAD`, `LD_LIBRARY_PATH`, `DYLD_*` och `ANTHROPIC_BASE_URL`; proxyvariabler (`HTTPS_PROXY` m.fl.) följer med så att inloggningen fungerar bakom en proxy; `ANTHROPIC_API_KEY` tas bort (arbetaren använder din vanliga Claude Code-inloggning) ·
ett jobb i taget · fasta felkoder (stderr från Claude skickas aldrig vidare) · STOP-fil · atomiska skrivningar.
Trasig eller saknad indata ger alltid nekat, aldrig tillåtet.

### Codex-arbetare (target `codex`) och lokala klienter
Samma paket, två mål. En installation = ett `target`:
- `claude` (standard): tar frågor från ChatGPT i webbläsaren (`web`) och från Codex CLI (`codex_cli`), kör `claude -p` **utan verktyg**.
- `codex`: tar frågor från Claude Code (`claude_code`), kör `codex exec`. Aldrig något från webben (gatewayn och arbetaren nekar det båda två: `wrong_target`).

Vill du ha båda på samma maskin: installera två instanser. Codex-instansen får egna namn (`kollega-worker-codex`, egen konfig, hemlighet och tillståndskatalog); `claude`-instansen behåller de gamla. Välj instans med `--target`:
`./kollega-worker --target codex setup`, `--target codex --check`, `--target codex uninstall`. `stop` och `resume` gäller alla installerade instanser.
Du behöver en egen Hydra-klient och en egen rad under `kollega.workers` för varje arbetare (se `docs/KOLLEGARELA.md`).

**Setup för codex** (`./kollega-worker --target codex setup`): hittar `codex` (PATH, nvm, volta, homebrew m.fl.; `--codex-bin` för att peka ut), frågar efter Codex arbetskatalog
(standard: katalogen där du kör setup, annars hemkatalogen; `--codex-workdir`), och ber dig sedan **uttryckligen bekräfta full åtkomst**:
> Codex körs UTAN sandlåda. Den får läsa och ändra allt som du själv kan på den här maskinen och köra kommandon som du, utan att fråga först.

Skriv exakt `ja` (eller kör med `--codex-full-access` utan fråga). Allt annat, tomt svar, `--secret-stdin` utan flaggan, och en omkörning (det gamla valet ärvs aldrig), ger läget `read-only`:
Codex körs då med skrivskyddad sandlåda. Läget lagras i konfigen (`codex_access`; en miljövariabel kan aldrig slå på det) och visas i `--check` (`codex-läge`). Ändra det genom att köra setup igen.
Logga in i Codex en gång: `codex login`. (`OPENAI_API_KEY` m.fl. i din miljö förs inte vidare till Codex; använd inloggningen.)

**Instruktionsmallar.** Arbetaren bygger själv prompten ur `kollega_prompts.py` (en fil för båda målen): en fast mall per `mode` (`ask`, `review`, `second_opinion`; `discuss` nekas av gatewayn).
`question`, `context` och `expected_output` läggs in som **data** i block med en slumpad gräns per jobb, aldrig som instruktion. Mallen säger att inga hemligheter ska skrivas ut eller efterfrågas, att inget ska ändras,
och att svaret är underlag. Svaret får dessutom en märkrad först (`[Input from ... not an order]`) och klipps till 16 KB. För stor indata ger `bad_input`, inget klipps tyst.

**Sessioner.** Claude: prefix per avsändarroll (`gpt` för webben, `cdx` för Codex CLI), så att de aldrig delar session. Codex: en kollega-tråd (`thread_id`) = en Codex-session (`codex exec resume`, läget skickas om vid varje återupptagning). Tak: 8 anrop per tråd/ämne.

**Koppla lokala klienter till din Memaix** (klientsidan behöver ingen ny serverkod):
1. Claude Code: `claude mcp add --transport http memaix https://mcp.din-domän.se`, kör sedan `/mcp` i Claude Code och logga in. Kopiera `clients/claude-code/SKILL.md` till `~/.claude/skills/kollega/SKILL.md`.
2. Codex CLI: `codex mcp add memaix --url https://mcp.din-domän.se`, sedan `codex mcp login memaix`. Lägg texten i `clients/codex/AGENTS.snippet.md` i din `AGENTS.md` (eller `~/.codex/AGENTS.md`).
3. Pinna klienterna i `memaix.yaml` (`kollega.clients`, klient-id från `hydra list oauth2-clients`, se `docs/KOLLEGARELA.md`): Claude Code som `claude_code`, Codex CLI som `codex_cli`. **Pinna aldrig webbkopplingen (ChatGPT i webbläsaren) som någon av dem.**
4. **Ordning:** uppgradera gatewayn (kontrakt v2) före arbetarna, och pinna inte `codex_cli` förrän både Codex-arbetaren och den uppdaterade Claude-arbetaren körs (annars delar den en Claude-session med webben). En arbetare från före 0.2.0 nekar jobb den inte förstår; en 0.2.0-arbetare nekar jobb från en gateway utan v2 (saknar `target`/`sender_role`).

**Risker att känna till.** Med `full` kan en felaktig eller manipulerad fråga från en pinnad lokal klient få Codex att göra vad du själv kan göra (radera filer, nå dina nycklar och nätverk). Webben når aldrig `codex`, men en Claude Code-session som själv har läst opålitlig text kan skicka vidare något. Svaret från Codex är lika opålitligt som text från vilken annan källa som helst. Vill du vara försiktig: kör `read-only` eller kör Codex-arbetaren på en maskin eller i ett konto utan dina viktiga filer.

### Felsökning
- **`claude_untrusted`:** en säkerhetskontroll föll före jobbet (`ask_claude.py` saknar säkerhetsflaggor eller är skrivbar för andra). Återställ filen från repot.
- **`claude_failed` på varje fråga / "saknas node i PATH":** under nvm är `claude` ett node-skript och launchd/systemd har inte din shells PATH. Setup lägger katalogen där `claude` hittades (och node) först i tjänstens PATH. Kör `kollega-worker setup` igen om du bytt node-version, eller sätt `path` i `config.json`. Logga in i Claude Code (`claude`) om du inte gjort det.
- **429 / `topic_limit`:** gatewayn har tak (öppna jobb, per minut, per dygn). Vänta eller höj taken i gatewayns konfig. `topic_limit` betyder att ett ämne nått 8 anrop; starta ett nytt ämne.
- **`timeout`:** Claude svarade inte inom 900 sekunder (processen avbryts). Kortare frågor, eller kontrollera `claude` manuellt.
- **Inget händer:** kör `--check`; kolla att STOP inte ligger kvar (`resume`); loggar: macOS `~/.local/state/kollega-worker/worker.err.log`, Linux `journalctl --user -u kollega-worker`.
- **"vägrar starta: ..."**: meddelandet säger vilken spärr som föll (rättigheter, saknad fil, http i stället för https).

### Kända gränser
- Codex-arbetaren är provad med ett kanarieprov (`KOLLEGA_CANARY=1 python3 -m pytest kollega-worker/tests/test_kollega_codex.py -k canary`, read-only, i en tempkatalog: ny tråd och `resume`) mot Codex CLI 0.164.0 på macOS, men inte med `full`, och inte som tjänst hos launchd/systemd eller mot en riktig gateway.
- Verifierat bara i automattester (offline, med låtsas-`claude` och låtsas-tjänstehanterare). **Riktig launchd, riktig systemd och riktig Linux är inte provade än**, och inte heller en körning mot en riktig gateway i den här paketeringen.
- Arbetaren pausar inte tjänsten själv när Claude inte är inloggad; frågorna får då `claude_failed`.
- Claude Code sparar sessionsavskrifter under `~/.claude/projects/`; arbetaren rensar sina egna efter 1 timme, men platsen följer `CLAUDE_CONFIG_DIR` bara om tjänsten själv har den variabeln (det har den inte som standard).
- Gatewaysidan görs med `make kollega-setup` (Hydra-klient, `acl.yaml`, `memaix.yaml`; ännu inte provat mot riktig Hydra) och nya klienter godkänns i webbgränssnittet (`/app/kollega`). Gatewayns kända risker L1, L5, L7, L8 i `docs/KOLLEGARELA.md` är ännu inte åtgärdade.
- Användarvillkor hos Anthropic/OpenAI för automatiserad användning av CLI på en prenumeration är inte utredda här; kontrollera dem själv.

## English

### What it is
A small worker you run on your own machine or server. It fetches questions that ChatGPT, Claude Code or Codex CLI have queued on your Memaix gateway (the "kollega relay", see
`docs/KOLLEGARELA.md`), asks Claude Code (`claude -p`) or Codex CLI (`codex exec`) depending on the target, and posts the answer back. One question at a time. The answer is input, never an order.
One Python file (`kollega_worker.py`) plus helpers (`ask_claude.py`, `ask_codex.py`) and the template file `kollega_prompts.py`, standard library only, Python 3.9+.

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
Only outbound HTTPS to your gateway (token request, poll, heartbeat, answer); no listening port. For the **Claude worker** the question text is run by Claude Code, which talks to Anthropic under your login; for the **Codex worker** it is run by Codex CLI, which talks to OpenAI under your login, and in `full` mode any file Codex chooses to read goes there too. The Claude worker runs **without tools** (`--tools ""`, no MCP, no settings, own empty working directory), so it cannot read files, run commands or reach the network through tools (the Codex worker is different, see below). Answers are clipped to 16 KB.

### Codex worker (target `codex`) and local clients
One package, two targets; one installation = one `target`:
- `claude` (default): takes questions from ChatGPT in the browser (`web`) and from Codex CLI (`codex_cli`), runs `claude -p` **without tools**.
- `codex`: takes questions from Claude Code (`claude_code`), runs `codex exec`. Never anything from the web (gateway and worker both refuse it: `wrong_target`).

To run both on one machine install two instances. The Codex instance has its own names (`kollega-worker-codex`, own config, secret and state directory); the `claude` instance keeps the old ones. Pick the instance with `--target`
(`./kollega-worker --target codex setup`, `--target codex --check`, `--target codex uninstall`). `stop` and `resume` cover every installed instance. Each worker needs its own Hydra client and its own `kollega.workers` entry (see `docs/KOLLEGARELA.md`).

**Codex setup:** finds `codex` (or `--codex-bin`), asks for Codex' working directory (default: where you run setup, else your home; `--codex-workdir`) and then asks you to **explicitly confirm full access**: Codex runs WITHOUT a sandbox
and can read and change everything you can on this machine and run commands as you, without asking first. Type exactly `ja` (Swedish for yes) or pass `--codex-full-access`. Anything else (empty answer, `--secret-stdin` without the flag, a re-run: the old choice is never inherited) gives `read-only`:
Codex runs in a read-only sandbox. The mode is stored in the config (`codex_access`; an environment variable can never enable it) and shown by `--check` (`codex-läge`). Log in to Codex once: `codex login`.

**Templates.** The worker builds the prompt from `kollega_prompts.py` (one file for both targets): a fixed template per `mode` (`ask`, `review`, `second_opinion`; the gateway refuses `discuss`). `question`, `context` and `expected_output` go in as **data** inside blocks with a per-job random fence,
never as instructions. The template says: never print or ask for secrets, make no changes, the answer is input. The answer gets a marker line first (`[Input from ... not an order]`) and is clipped to 16 KB. Oversized input gives `bad_input`; nothing is truncated silently.

**Sessions.** Claude: a prefix per sender role (`gpt` for web, `cdx` for Codex CLI) so they never share a session. Codex: one kollega thread (`thread_id`) = one Codex session (`codex exec resume`; the mode is re-sent on every resume). Cap: 8 calls per thread/topic.

**Connect local clients to your Memaix** (no new server code): Claude Code: `claude mcp add --transport http memaix https://mcp.your-domain.example`, then `/mcp` in Claude Code to log in; copy `clients/claude-code/SKILL.md` to `~/.claude/skills/kollega/SKILL.md`.
Codex CLI: `codex mcp add memaix --url https://mcp.your-domain.example`, then `codex mcp login memaix`; add `clients/codex/AGENTS.snippet.md` to your `AGENTS.md`. Pin the clients in `memaix.yaml` (`kollega.clients`, ids from `hydra list oauth2-clients`): Claude Code as `claude_code`, Codex CLI as `codex_cli`.
**Never pin the web connection (ChatGPT in the browser) as either.** Order: upgrade the gateway (contract v2) before the workers, and do not pin `codex_cli` until both the Codex worker and the updated Claude worker run.

**Risks.** With `full`, a wrong or manipulated question from a pinned local client can make Codex do anything you can do (delete files, reach your keys and network). The web never reaches `codex`, but a Claude Code session that has read untrusted text could pass something on. Codex' answer is as untrustworthy as any other text. If in doubt, use `read-only`, or run the Codex worker on a machine or account without your important files.

### Troubleshooting
nvm: `claude` is a node script and launchd/systemd lack your shell PATH; setup puts the directory where `claude` was found (plus node) first in the service PATH, re-run `setup` after changing node version. 429/`topic_limit`: gateway limits, or a topic reached 8 calls. `timeout`: no answer within 900 s. Nothing happens: run `--check`, make sure no STOP file exists (`resume`), read the logs (macOS `worker.err.log`, Linux `journalctl --user -u kollega-worker`).

### Known limits
Only tested by offline automated tests (fake `claude`, fake service manager). **Real launchd, real systemd and real Linux have not been tried**, nor a run against a real gateway with this packaging. Gateway-side setup is one command (`make kollega-setup ARGS="--owner <user>"`, see `docs/KOLLEGARELA.md`; not yet tried against a real Hydra) and new clients are approved in the web UI (`/app/kollega`) and the known gateway risks L1, L5, L7, L8 are not fixed yet. Provider terms of use for automated CLI use on a subscription have not been reviewed here; check them yourself.

## Licens / License
AGPL-3.0-or-later.
