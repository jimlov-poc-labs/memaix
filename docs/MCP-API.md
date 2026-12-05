# Memaix MCP-API — verktygsreferens

Kontraktet för vad man kan göra via MCP mot en Memaix-instans. Detta är gränssnittsspecen som
gatewayen implementerar (se `BUILD.md` för bygg-ordning). PM-modulens verktyg dokumenteras i
`ADDON-PM-BUILD.md`.

## Grundläggande

- **Transport:** Streamable HTTP MCP. En connector-URL (instansens publika adress).
- **Autentisering:** OAuth 2.1 (PKCE + CIMD). Varje anrop sker som en identifierad användare.
- **`project` är obligatoriskt** i alla verktyg utom `whoami`. Det avgör vilken brevlåda,
  kalender, mapp och vault som används.
- **Rollkontroll (RBAC):** före varje anrop kontrolleras att användaren har minst den roll som
  krävs på `project`. Bobrs `access_denied`. Roller: `reader` < `collaborator` < `owner`.
- **Tider:** ISO 8601 med tidszon (`2026-06-28T14:00:00+02:00`).
- **Skrivningar i minne/backlog** returnerar en referens till den (asynkrona) git-historiksnapshoten (spårbarhet).

## Felmodell
| Fel | När |
|---|---|
| `access_denied` | Saknar roll/projekt-access |
| `not_found` | Okänt id/sökväg/projekt |
| `validation_error` | Saknade/felaktiga argument |
| `feature_disabled` | T.ex. `email_send` när `allow_send: false` |
| `backend_error` | Fel mot mejl/kalender/filer |

---

## Mejl  (backend: IMAP/SMTP)

| Verktyg | Parametrar | Returnerar | Roll |
|---|---|---|---|
| `email_list` | `project, folder="INBOX", limit=20` | `[{id, from, subject, date, snippet, unread}]` | collaborator |
| `email_read` | `project, id` | `{id, from, to, cc, subject, date, body, attachments:[{name,size}]}` | collaborator |
| `email_search` | `project, query, limit=20` | `[{id, from, subject, date, snippet}]` | collaborator |
| `email_attachments` | `project, id` | `[{attachment_id, filename, mimetype, size, disposition, content_id}]` — laddar inte ner innehållet | collaborator |
| `email_attachment_get` | `project, id, attachment_id` | `{id, attachment_id, filename, mimetype, size, content_base64}` — max 10 MB, större ger fel | collaborator |
| `email_export_pdf` | `project, id` | `{id, filename, mimetype, size, rendered_from, content_base64}` — huvudrader + kropp som PDF, inga externa resurser hämtas | collaborator |
| `email_create_draft` | `project, to, subject, body, cc?, in_reply_to?, account?` | `{status, subject, account}` — `account` = lådan utkastet hamnade i | collaborator |
| `email_send` | `project, to, subject, body, cc?` | `{sent:true}` | **owner** + `allow_send` |

> Standard: AI:n skapar utkast. `email_send` är avstängt tills `allow_send: true` i config.

## Kalender  (backend: CalDAV)

| Verktyg | Parametrar | Returnerar | Roll |
|---|---|---|---|
| `calendar_list` | `project, start, end` | `[{id, title, start, end, location, attendees}]` | collaborator |
| `calendar_find_free` | `project, duration_min, within_start, within_end` | `[{start, end}]` | collaborator |
| `calendar_create` | `project, title, start, end, attendees?, location?, description?` | `{id}` | collaborator |
| `calendar_update` | `project, id, {title?, start?, end?, ...}` | `{id}` | collaborator |
| `calendar_delete` | `project, id` | `{deleted:true}` | collaborator |

## Filer  (backend: WebDAV)

| Verktyg | Parametrar | Returnerar | Roll |
|---|---|---|---|
| `files_list` | `project, path="/"` | `[{path, name, type, size, modified}]` | collaborator |
| `files_read` | `project, path` | `{path, content, mime}` | collaborator |
| `files_search` | `project, query, path="/"` | `[{path, matches}]` (träffar från Nextcloud har `untrusted: true`) | collaborator |
| `files_stat` | `project, path="/"` | `{exists, path, type, size, etag?, modified?, cached?, age_s?}` | collaborator |
| `file_store_health` | `project` | `{active, storage, kind, down_for_s, probe, quota, sync, write_breaker, errors_24h}` (`{active:false}` om projektet inte är aktiverat); läser bara lagrat läge, inga anrop mot Nextcloud, inga hemligheter | owner |
| `file_store_switch` | `project, action` (`status`, `compare`, `freeze`, `unfreeze`, `resume_sync`, `activate`, `rollback`) | `status`/`compare`/`freeze`/`unfreeze`/`resume_sync`: ett litet läge (`compare` är skrivskyddad och läser båda sidor). `activate` och `rollback` ändrar inget själva: `{pending: true, action_id, preview}`, en person godkänner i webbens utkorg (aldrig via MCP, `outbox_approve` eller dialog) | owner |
| `nc_files_write_binary` | `project, path, content_base64, create_only=true, protected=false` | `{path, size, sha256}` | collaborator. Samma innehållsregler som webbuppladdningen på de avkodade byten, före skrivning: en ändelse som är png, jpg, jpeg, webp, gif, pdf, docx, xlsx, pptx, csv, txt, md eller epub, rätt filhuvud, ZIP-innehåll utan makron/OLE/körbart (docx, xlsx, pptx, epub), strikt UTF-8 utan NUL (csv, txt, md), högst 5 MiB. Nekat ger ett fel med en fast engelsk mening om vad som stoppades och varför (se AI-CLIENTS.md). Andra ändelser (t.ex. `.bin`, `.zip`, utan ändelse) nekas |
| `files_write` | `project, path, content, protected=false, create_only=false, if_match=null` | `{path, bytes}` | collaborator (befintlig skyddad fil kräver `protected=true`). Text: bara md, txt, csv, tsv, json, yaml, yml, xml, rst och log (konstanten `ALLOWED_TEXT_EXTENSIONS`) skrivs som text; allt annat (html, py, sh, exe ... samt namn utan ändelse) nekas med en fast mening. Binära typer (png, jpg, jpeg, webp, gif, pdf, docx, xlsx, pptx, epub, docm, xlsm, pptm, dotm, xlsb, odt, ods, odp, zip, jar) nekas med pekare till `nc_files_write_binary`; NUL nekas. Gäller även `nc_files_write` |
| `files_move` | `project, from_path, to_path, overwrite=false, protected=false` | `{moved, from, to, kind, protected, replaced_trash_id}` | collaborator. En fil får inte byta till en annan tillåten filtyp (t.ex. .pdf till .docx), och en fil av tillåten typ får bara få en tillåten ändelse (`Renaming to .html is not allowed; allowed types: ...`). Befintliga filer med annan ändelse (py, html, utan ändelse) kan flyttas och döpas om bara till samma ändelse. Samma regler gäller `trash_restore` med `to_path`. Namn med kolon eller utan namn före ändelsen nekas. Överskrivning av en befintlig fil med icke-godkänd ändelse nekas (radera och skriv ny); gamla ångra-poster från icke-godkänd till godkänd ändelse nekas vid ångra. Gäller även `nc_files_move` |
| `files_delete` | `project, path, reason, recursive=false, expected_count=null, protected=false` | `{deleted, trash_id, ...}` eller `{deleted:false, count, sample, needs}` | collaborator |

## Minne  (backend: SQLite aktivt + git async historik)

| Verktyg | Parametrar | Returnerar | Roll |
|---|---|---|---|
| `memory_read` | `project, note` | `{path, content}` | reader |
| `memory_search` | `project, query` | `[{path, snippet}]` | reader |
| `memory_append` | `project, note, text` | `{path, commit}` | collaborator |
| `memory_write` | `project, note, content` | `{path, commit}` | collaborator |
| `memory_history` | `project, note?, limit=20` | `[{commit, author, date, message}]` | reader |
| `memory_revert` | `project, commit` | `{reverted_to, new_commit}` | collaborator |

> Skrivningar landar i SQLite (aktivt tillstånd); git snapshottar historik **asynkront** — `commit`-
> refen pekar på historikpunkten. `note` är en sökväg i projektets vault, t.ex. `decisions.md` eller
> `about-bob.md`.

## Backlog  (markdown med frontmatter i vaulten)

| Verktyg | Parametrar | Returnerar | Roll |
|---|---|---|---|
| `backlog_add` | `project, title, description, category?, author?` | `{id, status:"inbox"}` | collaborator |
| `backlog_list` | `project, status?, category?, limit?, offset?` | `{items:[{id, title, status, category, value, complexity, risk, assignee, version, updated_at}], total, offset, limit, next_offset}` — slim (ingen description/kommentarer, använd `backlog_get`), sidindelad, `limit` default 50, tak 200 | reader |
| `backlog_get` | `project, id` | fullt item (frontmatter + text) | reader |
| `backlog_score` | `project, id, value?, complexity?, risk?` | uppdaterat item | collaborator |
| `backlog_comment` | `project, id, text` | `{ok, commit}` | collaborator |
| `backlog_set_status` | `project, id, status` | uppdaterat item | **owner** |

> Statusflöde: `inbox → triaged → evaluated → approved/rejected → in-dev → done`.
> Poäng 1–10: `value` (nytta), `complexity` (komplexitet), `risk` (säkerhet/risk).

## Konto  (länka externa OAuth-konton)

| Verktyg | Parametrar | Returnerar | Roll |
|---|---|---|---|
| `account_link` | `provider` | `{url}` — redirect-länk för OAuth-flöde | alla |
| `account_list` | — | `[{provider, account, linked_at}]` | alla |
| `account_unlink` | `provider, account` | `{ok}` | alla |

> Stödda providers konfigureras per instans i `memaix.yaml` (google, microsoft m.fl.).

## Onboarding

| Typ | Namn | Beskrivning | Roll |
|---|---|---|---|
| prompt | `onboarding_interview` | Föreslaget prompt-flöde för ny-användarintervju | alla |
| verktyg | `onboarding_complete` | `profile_content` → lagrar profil + sätter klar-flagga | alla |

> `whoami` returnerar `needs_onboarding: true` + `onboarding_action` när användaren saknar profil.
> AI:n initierar intervjun utan att användaren behöver be om det.

## Övrigt

| Verktyg | Parametrar | Returnerar | Roll |
|---|---|---|---|
| `whoami` | — | `{user_id, projects:{name:{role}}, needs_onboarding, profile_status, onboarding_action?}` | alla |

## PM-modulen (tillägg)
`pm_*`-verktyg (sprintplanering, WBS, milstolpar, schemaläggning, RAID, statusrapport) har full
signaturreferens i **[MCP-API-PM.md](MCP-API-PM.md)**. De följer samma konventioner: `project`
obligatoriskt, RBAC, artefakter som git-committad markdown.

## Versionering
Detta är v1 av gränssnittet. Tillägg av verktyg/fält är bakåtkompatibelt; ändrad semantik på
befintliga verktyg höjer major-version och dokumenteras här.
