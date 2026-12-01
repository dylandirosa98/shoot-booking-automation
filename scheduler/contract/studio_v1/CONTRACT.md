# Studio ⇄ Django scheduler API — contract (v1)

**Goal (Dylan, 2026-11-30):** during the transition the team uses *both* scheduler.puckpromedia.com (the Django app) and
Studio → Schedule on video.puckpromedia.com, and **both have exactly the same effect** because there is **one engine**: the
Django app. Studio's Schedule tab becomes a second set of screens that reads and writes through this API. Later the
engine moves to the platform (`SCHEDULING_ENGINE=platform`, the code already on `feat/scheduling-section`) and the
Django app is retired.

Only one engine may ever run at a time: one Pipedrive webhook receiver, one Calendar sender/poller, one reminder worker.
In "django" mode the platform must NOT run its own poller/webhooks/reminders; it only calls this API.

## Transport

- Base: `${SCHEDULER_API_URL}/api/studio/v1/` on the Django app (e.g. `https://scheduler.puckpromedia.com/api/studio/v1/`).
- Every path below is the platform path with `/api/scheduling/` replaced by `/api/studio/v1/` (trailing slash optional on
  the Django side; the platform sends no trailing slash). Same HTTP method, same JSON request body, same query string.
- Auth: `Authorization: Bearer <STUDIO_API_SECRET>` (new Django env var; constant-time compare; endpoint returns 401 when
  missing/wrong and 503 when `STUDIO_API_SECRET` is unset). Exempt these views from login (`login_not_required`) and CSRF.
- Acting user: header `X-Studio-User: {"id":"…","name":"…","email":"…","role":"admin"|"manager"}` (JSON). Required on
  every call. Django trusts it (the secret already proves the caller is the platform) and uses it for (a) role rules
  below and (b) the audit trail (event messages may say "by <name>").
- Body: JSON (`content-type: application/json`), max 256 KB. Response: JSON.
- Errors: `{"error": "<human sentence>"}` with the status codes used by the platform today (400 validation, 403 role,
  404 not found, 409 conflict, 413 too large). Messages should match the platform's wording where it exists (see
  fixtures/actions.json) — the UI shows them verbatim.
- Role rules (same as the platform): admins and managers can do everything except these admin-only actions:
  `DELETE shoots/{id}`, `DELETE videographers/{id}`, `DELETE editors/{id}`, `PATCH manage` (403 for managers with the
  platform's message).

## Data conventions (must match exactly — the existing React pages consume these objects unchanged)

- camelCase keys exactly as in the fixtures; integer ids are the Django primary keys.
- Datetimes: UTC ISO-8601 with milliseconds and `Z`, i.e. JavaScript `toISOString()` format `2026-12-01T23:00:00.000Z`.
  Null when absent.
- Booleans are JSON booleans. Optional strings are `""` (not null) where the fixtures show `""`.
- `displayClientName` = `client_name_override or client_name`.
- Invite `eventId` = Django `google_event_id`; `drivePermissionId` = `google_drive_permission_id`;
  shoot `driveFolderId/driveFolderUrl/driveError` = `google_drive_folder_*`.
- Videographer `serviceStates` = `service_state_codes` (falls back to home state).
- Every response object shape: see `fixtures/*.json` (GET) and `fixtures/actions.json` (actions: method, path, request,
  status, response). Keys may not be added or removed without updating the platform. Extra keys are tolerated by the UI
  but avoid them.

## Endpoints

| Platform path (`/api/scheduling/…`) | Method | Fixture | Notes |
|---|---|---|---|
| `overview` | GET | overview.json | Django `dashboard()` data. `shoots` = upcoming, not cancelled, soonest first, "current invitee" = last *pending* sent invite (dashboard rule). `attention` = open "needs attention" events (see Events). `mode` = connection summary (see Mode). `byState` keys = the 10 northeast states, every state a videographer serves. Retry missing client names like the dashboard does. |
| `shoots?filter=&q=` | GET | shoots-all.json, shoots-filtered.json | Django `shoots_list()`: filters all/upcoming/past/pending/confirmed/failed/cancelled, "current invitee" = last *sent* invite (list rule). `q` = case-insensitive search on title, client name, override, location. `tabs` = `[key,label,count]`. |
| `shoots` | POST | actions.json "create shoot by hand" | Create a shoot without a Pipedrive activity via `handle_new_shoot` (geocodes when no lat/lng; ranked; nobody invited; owner told). Validation as platform (location required, valid date, duration 15–1440, lat/lng bounds). |
| `shoots/{id}` | GET | shoot-1.json, shoot-4-confirmed.json | Django `shoot_detail()`: `invites` (with nested `videographer` roster object), `eligible` (all active, `inviteStatus`, `sendDisabled`), `reorderable` (unsent queue entries), `ranked` (`rank_for_shoot`), `manualSendAvailable`, `confirmedVideographer`, `events`, `reminders`, `defaults` (the two description templates' default requirement/request texts — same strings as the Django template), `mode`. |
| `shoots/{id}` | PATCH | actions.json "edit …", "cancel shoot", "reopen shoot" | `clientName` (blank or equal to Pipedrive name clears the override, same as `edit_client_name`), `notes`, `title`, `location` (re-geocode when it changes and no lat/lng given), `shootAt`, `durationMinutes`, `lat`, `lng`, `status: "cancelled"` (cancel: withdraw every pending/accepted invite's Calendar event, mark invites cancelled, shoot cancelled, owner event) or `status: "pending"` (reopen a cancelled shoot, clear confirmed videographer). Returns `{shoot}`. |
| `shoots/{id}` | DELETE | actions.json | admin-only. Cancel first (withdraw invites), then delete. |
| `shoots/{id}/send` | POST | actions.json "save notes", "manual send" | `action: "save_notes"` builds notes from the description template exactly like `_invite_notes_from_post` (request keys: `descriptionType` individual/full_game/custom, `for`, `location`, `playerInfo`, `teamInfo`, `rink`, `requirements`, `requests`, `notes`) and saves; `action: "send"` also calls `manual_send_to_videographer`. Response `{ok, message}`; `ok:false` + message when the Calendar send failed (it is retried by the poller). |
| `shoots/{id}/queue` | POST | actions.json "add to queue" | `{videographerId, waitHours}` → `add_to_manual_queue`. |
| `shoots/{id}/reorder` | POST | actions.json "reorder queue" | `{inviteIds:[…], waitHours:{id:hours}}` → `reorder_queued_invites`. |
| `invites/{id}/remove` | POST | actions.json "remove from queue" | NEW in Django: delete an invite that was never sent (no `google_event_id`, status pending/cancelled, no responded_at); renumber ranks; turn `queue_enabled` off when no queue entries remain. 400 otherwise with the platform message. |
| `invites/{id}/accept` | POST | actions.json "test: mark accepted" | Test helper = `simulate_accept`. 403 when Calendar is live (real Google client in use); 404/409 like the platform. |
| `invites/{id}/escalate` | POST | actions.json "test: run deadline check" | Test helper = `simulate_escalate`. Same guards. |
| `editors` | GET | editors.json | Django `edits_dashboard()` data: `stats`, `trigger` (edit activity types from settings), `editors` (with `ranks`, `activeJobCount`), `jobs` (latest 50 non-cancelled by due date, with `editorName`). |
| `editors` | POST | actions.json "add editor" | create Editor + EditorVideoTypeRank rows. Rank clash with another editor → 409 "<Name> is already #N for <Type>." |
| `editors/{id}` | PATCH / DELETE | actions.json | update (ranks replace all ranks of the editor) / admin-only delete. |
| `edit-jobs/{id}` | PATCH | actions.json "edit job: …" | NEW: `action` cancel / reopen / assign (`editorId`; create the ClickUp task if none) / retry_clickup. |
| `videographers` | GET / POST | videographers.json, actions.json | roster CRUD incl. `serviceStates` (VideographerServiceState rows), `geocode:true` = look up lat/lng from address/city when blank. Validation as platform. |
| `videographers/{id}` | PATCH / DELETE | actions.json | DELETE admin-only; shoots confirmed with them go back to pending. |
| `manage` | GET | manage.json | settings, videographers, editors, leads (50 newest FacebookLead), reminders (50 newest ShootReminder) + `reminderCounts`, `lastPoll` (`{at, checked, accepted, declined, escalated, retried}` from the last poll run; store it), `mode`, `states` (northeast), `usStates` (all US + DC). |
| `manage` | PATCH | actions.json "save settings" | admin-only; updates SchedulingSettings. |
| `events/{id}` | POST | actions.json "dismiss…" | resolve one "needs attention" event. |
| `automation` | POST | actions.json "check replies now" | run `poll_all_pending_invites` now (never sends text reminders). Response `{status:"ran", poll:{checked,accepted,declined,escalated,retried}, names, reminders:null, reconcile:null}`. |
| `leads/{leadgenId}/retry` | POST | actions.json "retry facebook lead" | re-run `ingest_facebook_lead(leadgen_id=…)`. |
| `opportunities?date=&rink=&filter=&q=` | GET | opportunities.json, opportunities-open-deals.json | `load_saved_report()` filtered like `game_opportunities()`. Shape = fixture (camelCase wrapper; inner report objects keep their snake_case keys as stored). |
| `me` | — | — | NOT proxied (the platform answers it). |
| machine endpoints (`webhooks/*`, `footage/*`, `opportunities/sync`, `client-names/sync`) | — | — | NOT part of this API. In django mode they stay on the Django app exactly as today. |

Additionally the existing footage feed gains `?ids=1,2,3` (only those shoots, same JSON) so the platform can mirror one
changed shoot into its Studio project immediately.

## Events ("needs attention" + per-shoot activity)

Django has no events table today (it only emails the owner). Add model `ScheduleEvent(at, kind, shoot FK null on delete,
message, resolved_at)` + migration. Record events at the same moments the platform engine does:
`booking_needed` (every `notify.booking_needed` call, in addition to the email), `confirmed` (`_mark_accepted`:
"Confirmed with <name>."), `cancelled`, `reopened`, `studio_edit`. "Open" = `kind='booking_needed' and resolved_at is
null`. Resolve all open events of a shoot when it is manually sent, confirmed, or cancelled. JSON shape: `{id, at, kind,
shootId, message, resolvedAt}`.

## Mode (connection summary)

`{liveWrites, testing, automation, calendar:"google"|"fake", drive:"google"|"off", clickup:"clickup"|"fake",
pipedriveRead, pipedriveWrite, pipedriveWebhook, facebookWebhook, ownerEmail, opportunitiesSync, footageFeed,
reminders:"off"|"dry-run"|"sending"}` derived from Django settings: `liveWrites` = real Google Calendar client in use;
`automation` = the APScheduler poller runs; `testing` = false.

## Equivalence rules

1. Same request → same effect and same response shape as the platform engine on the same data (the parity harness in
   `scripts/scheduling-parity/` checks this).
2. The Django UI and this API call the same orchestrator functions; no duplicated business logic in the API layer.
3. Times are stored and compared in UTC; Eastern only for display.
