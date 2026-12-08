# Operator steps the framework cannot do for you

Everything else is code. These steps need a human with the customer's logins, once per customer unless
noted. Each says what the framework checks afterwards. Re-sealing always runs from the framework checkout:
`cd ~/Projects/mseo && bin/mseo workspace seal --workspace S --pull-test`. The examples below use the workspace
`acme`; `S` stands for any workspace.

## 0. Google API credentials (once per workspace, and after a revoke)

Every Google source pulls through its API, so each workspace needs three credentials. The Google Cloud project and
its Desktop app OAuth client are set up once (README, "API-first setup for a workspace").

1. Put Google Ads, GA4, Search Console and Business Profile on `adapter: api` (`mseo workspace init acme --no-prompt
   --set '$.accounts.ga4.adapter=api' ...`), and set any `check: manual` back to `auto`. Seal and doctor refuse
   `adapter: export`, `adapter: browser` (unless the account sets `api: false`) and `check: manual`, and name the
   field.
2. Run the consent for each credential, signed in to Chrome as the Google account the workspace expects
   (`identity.email`, or the account's `identity_override.email`):

   ```bash
   mseo auth google --workspace acme --client-file ~/Downloads/client_secret_....json   # GA4 and Search Console
   mseo auth google-ads --workspace acme --client-file ~/Downloads/client_secret_....json --customer-id <10-digit id>
   mseo auth google-business --workspace acme
   ```

   Add `--login-customer-id <manager id>` to `google-ads` when the account is reached through a manager account.
   `google-ads` always needs `--client-file` and `--customer-id`; `google` reuses its stored client on a later run,
   and `google-business` reuses the client stored for Business Profile or Google Ads. Each consent also asks for
   `openid email`, and the email that gave consent is stored with the token. If it is not the expected one, the
   command refuses (exit 1), names both emails and the field to change, and stores nothing.
3. `mseo auth status --workspace acme` lists each credential's Keychain item (`mseo.acme.google_oauth`,
   `mseo.acme.google_ads_api`, `mseo.acme.google_business_api`), its consent email and its scopes. It makes no
   network call. "consent email not recorded" means the credential predates this check: run its auth command again,
   or the weekly run refuses it.
4. `mseo workspace seal --workspace acme --approve`, then `mseo client validate --workspace acme` (step 10).

**Re-auth.** A `precheck_failed`, `api_auth_failed` or `api_no_access` alert names the command for the credential
that failed: `mseo auth google --workspace S` for GA4 and Search Console,
`mseo auth google-ads --workspace S --client-file FILE --customer-id ID` for Google Ads, and
`mseo auth google-business --workspace S` for Business Profile. Run it, check with `mseo auth status --workspace S`,
then `mseo run weekly --workspace S --unscheduled` to pull now.

## 1. Google Ads report script (one-time; the Google Ads fallback)

Google Ads pulls through its API. The report script and its Sheet are only the fallback, used when the Ads API is
disabled or out of quota. Changes are never applied from Sheet data: a batch proposed from it marks every item
`appliable: false`.

1. Create an empty Google Sheet in the customer identity's Drive. Copy the ID from its URL
   (`/spreadsheets/d/<ID>/edit`) into `customer.json` as `accounts.google_ads.scripts_sheet_id`.
2. Share the Sheet with the Google Ads login that will own the script (view is enough for the identity, because the script
   runs as the login that authorizes it).
3. Print the script: `mseo ads script install --workspace S --dry-run`. In Google Ads: Tools > Bulk actions >
   Scripts > plus, paste, Authorize, Preview once (the Sheet fills), then schedule Weekly, Monday, 03:00 account time.
4. Re-seal (`bin/mseo workspace seal --workspace S --pull-test` from the checkout).

Check: `mseo doctor` shows the Sheet ID while `accounts.google_ads.adapter` is not `api`. On `adapter: api` the
Google Ads API reads no Sheet, so neither `mseo doctor` nor `mseo workspace init` asks for the ID; without one, the
fallback pulls through the Report Editor. A fallback `google_ads` run record from the Sheet has `seen_via:
sheet:<ID>`.

## 2. The weekly sign-off

The weekly run proposes a numbered batch of Ads changes (`data/batches/<batch_id>.json`) and the week report email
lists every item with the commands to decide it. The four change types are a negative keyword, pausing a keyword,
pausing an ad group and a budget change. Nothing changes the account without your decision.

1. Decide every item. Each decision needs a terminal on stdin (an agent session cannot make one), is recorded with
   your name under `~/.config/mseo/approvals/<slug>/<batch_id>.json`, and is final: an item takes one decision.

   ```bash
   mseo actions approve --workspace acme --batch <batch_id> --items 1-3 --by <name>
   mseo actions reject --workspace acme --batch <batch_id> --items 4 --reason "budget review with client" --by <name>
   ```

   `--items` takes numbers and ranges (`1,3-5`). `approve --all` approves every item still `proposed`. A rejection
   needs `--reason`; there is no `reject --all`.
2. Optional: `mseo actions apply --workspace acme --batch <batch_id> --dry-run` reads each target, runs the drift
   check and validates the operations with Google (`validate_only`). It sends no change and writes nothing.
3. `mseo actions apply --workspace acme --batch <batch_id>` needs a current seal. For each approved item it reads
   the target, checks nothing drifted since the proposal, validates the operations, applies them through the Google
   Ads API and re-reads the target to confirm. Each item ends `applied`, `drifted`, `invalid`, `failed` or
   `unconfirmed`, and each applied operation writes `data/changes/<batch_id>-<n>-<k>.json` with its undo. Items
   from Sheet data are skipped with "proposed from Sheet data; re-propose after an API pull". Nothing is retried:
   the next weekly run proposes an item again if its rule still fires. Exit 1 when an item it tried did not end
   `applied`.
4. To take a change back: `mseo actions undo --workspace acme --change <batch_id>-<n>-<k>`. It writes a one-item
   batch of type `undo` and prints its commands. Approve and apply it like any batch. If the target has changed
   since the change was re-read, the undo item ends `drifted` and nothing is sent.

Items still `proposed` when a newer batch is proposed become `expired`. The next week report lists what was applied
and what was rejected. A batch written before this change (`mseo.batch/1`) is history only: `apply` refuses it with
"re-propose this batch".

### Decisions in your own to-do list (optional)

With `~/.config/mseo/todo.toml`, the weekly job files one to-do per decision, with the commands in its notes, and the
report links the to-do instead of printing the commands:

```toml
command = "/Users/me/.local/bin/todo"     # full path of your to-do program
url = "https://todo.example.com/#{id}"    # where one to-do opens
project = "mseo"                          # optional
```

`mseo/todo.py` lists the four calls the program must accept (`add`, `list`, `done`, `drop`). `mseo actions approve`,
`reject` and `apply` update the list at once; an article or post you publish is closed by the next weekly run. Closing
a to-do yourself approves nothing, and it is filed again while its decision waits. If the list cannot be reached, the
report prints the commands and says so under "To-do list". Delete the file to go back to commands in the report.

## 3. WordPress application password

In WordPress: Users > the editor user > Application Passwords > add `mseo`. Then:

`mseo workspace init S` asks for it with hidden input and stores it. To store or replace it on its own, write
`{"site":"https://<domain>","user":"<username>","app_password":"<password>"}` to a file outside any repo (never on
the command line: shell history keeps arguments), then:

```bash
mseo secret set --workspace S --source wordpress --replace < wordpress.json && rm wordpress.json
```

Check: `mseo doctor --workspace S` passes the credential check, and `mseo wp verify --workspace S` lists the capabilities.

## 4. Business Profile access for the agent identity

Business Profile > People and access > add the identity email as Manager (there is no view-only role). Then set
`accounts.business_profile.check` back to `auto`, remove `identity_override`, and re-seal. The account that runs
`mseo auth google-business` must be the one with this access.

## 5. Alerts and the heartbeat

`~/.config/mseo/alerts.toml`: `from`, `to`, and `heartbeat_url` (a dead-man's-switch URL from any push monitor). The
watchdog runs at 03:00, 09:00 and 21:00 and GETs the URL after a successful pass, but only when no scheduled
workspace has a missed run (`not_run`) or stale data. Otherwise it withholds the ping, so the monitor alerts you
away from the Mac within a day of a missed weekly run. Jobs never ping. Store the sender's app
password with `mseo alerts password --workspace S` (reads stdin). Mail goes out over TLS through
`smtp.gmail.com:465` unless `smtp_host` and `smtp_port` name another server: 465 is TLS from the start, 587 uses
STARTTLS, and any other port needs `smtp_starttls = true` or `false`. While `heartbeat_url` is missing, `mseo doctor` fails on
"heartbeat configured" and the watchdog emails `heartbeat missing` once a day.

## 6. PageSpeed Insights key

Needed whenever the workspace has a site (`business.site`): the weekly after step audits it. Create an API key in a
Google Cloud project with the PageSpeed Insights API enabled, write `{"key":"<the key>"}` to a file outside any repo,
then store it in the Keychain as `mseo.S.pagespeed`:

```bash
mseo secret set --workspace S --source pagespeed < pagespeed.json && rm pagespeed.json
```

Add `--replace` to overwrite a stored key. The job wrapper reads the item and sets the variable named by
`site_audit.psi_key_env` (default `MSEO_PSI_KEY`) for the job, unless that variable is already set; no key is
written into a plist. For `mseo site audit` run by hand, export the variable in your shell. While the item is
missing, `mseo doctor` fails and names it, and the audit calls PageSpeed without a key (Google answers HTTP 429).

## 7. IndexNow key (optional, Bing and partners)

Generate a key (any 8-128 character token), host it at `https://<domain>/<key>.txt` (upload through WordPress media
or the host), set `site_audit.indexnow_key`. `mseo publish` pings IndexNow after each published article.

## 8. AI visibility answers

`mseo ai-visibility prompts --workspace S` prints the prompt set. Run each prompt on each engine (or point
`MSEO_AI_CHECK_CMD` at a tool that does) and save the answers as the JSON the command describes, then
`mseo ai-visibility run --workspace S --answers FILE`. Monthly.

## 9. When an alert arrives

Each alert names a failure class. A person fixes the ones below. The job cannot fix them and does not retry.
After the fix, the next scheduled run picks the source up again, or run `mseo run weekly --workspace S --unscheduled`
to pull now.

- `precheck_failed`: a required source (Google Ads, GA4, Search Console) failed its run-start API check, so the job
  ended `refused` and pulled nothing. The alert names the source, the check and the command, usually a re-auth
  (step 0). An optional source that fails the same check is only skipped, with the check's class.
- `api_auth_failed`: the source's Google API credential is missing, expired or revoked, or a scope is missing. Run
  the source's auth command (step 0, "Re-auth").
- `api_no_access`: the Google account that gave consent cannot see the site, property or account. Grant it access,
  or run the auth command again as an account that can.
- `config_mismatch`: the credential's consent email is not the expected one, an account ID does not match what the
  API returned, or the rankings project does not match the install. Fix `identity.email`,
  `accounts.<source>.identity_override.email` or `accounts.<source>.id` and re-auth as needed, then
  `mseo workspace seal --workspace S --approve`.
- `identity_mismatch`: a Chrome profile (a source on a browser adapter) is signed in to another Google account. The
  run stopped and kept only what it pulled before. Sign the profile in to the account the alert names, then
  `mseo doctor --workspace S --sign-in`.
- `login_expired`: a Chrome profile is signed out. Sign it in again, then `mseo doctor --workspace S --sign-in`. Only
  that account's sources were skipped.
- `agent_login`: the agent did not run on the operator's Claude subscription. Run `claude /login`, then
  `mseo doctor --workspace S --sign-in`.
- `browser_not_connected`: Claude in Chrome is not connected in the Chrome profile the alert names. Open Chrome in
  that profile, connect the Claude extension there, then `mseo doctor --workspace S --sign-in`.
- `no_access`: the account cannot see the source. Grant access (Business Profile: step 4), then
  `mseo doctor --workspace S --live`.
- `unchecked`: the source has no account check. Set `accounts.<source>.adapter` to `api` and run its auth command
  (step 0), then `mseo workspace seal --workspace S --approve`.
- `seal_blocked`, or a "would block the next weekly run" warning: a sealed field or the facts file changed. Run
  `mseo workspace seal --workspace S --approve`, read the change it shows and confirm.
- `monthly_draft`: the month's report draft has `TODO:` notes. Fill them in `data/reports/<month>.md`. The reminder
  stops once none is left.

Any other class is a fault in the system: it needs a code or config fix, and it counts against the trial and the
gate. That covers `page_changed`, `agent_error`, `crash`, `identity_unconfirmed`, `account_unproven`,
`budget_exceeded`, a killed or crashed job, and these three:

- `fallback_used`: the source came through the browser because its API was disabled or out of quota. The run record
  carries `fallback_reason`. Fix the API cause (enable the API in the Cloud project, or wait out the quota).
- `stale_required`: a required source had no fresh `ok` record, so no week (weekly job, `refused`) or no report
  (monthly job, `failed`) was built. Fix the source named in the alert, then
  `mseo run weekly --workspace S --unscheduled`. The monthly job fires again the next day by itself.
- `after_step_failed`: building the week failed. Run `mseo week assemble --workspace S` and read the error.

## 10. Validating a customer on the API

The exit gate for an API-first customer: two scheduled weekly runs and one monthly run, each with every source pulled
by API and no failure the system could have fixed. Your only actions are the sign-offs.

1. Add `data/**/_test/` to the workspace's `.gitignore`. New workspaces get it from the template. Existing ones do
   not, so add it by hand before the first test run.
2. `mseo workspace seal --workspace S --approve` if anything sealed changed.
3. `mseo client validate --workspace S`. It runs the seal's config rules without writing a seal, every doctor check
   (with the run-start API checks when the Keychain is in reach) and, when Google Ads is enabled, a `validate_only`
   write probe on one campaign budget, so nothing changes. Fix what it reports and run it again until it exits 0.
   Exit 1 means a check failed, 3 that the workspace could not be opened. `--all` checks every workspace.
4. `mseo schedule generate --workspace S --load` writes and loads the weekly and monthly plists, plus the sign-in
   plist while a source is on a browser adapter. It stores the workspace's slot in the operator's state folder
   (`~/.local/state/mseo/schedule/slots.json`, never in the workspace): the lowest free one, 90 minutes apart on the
   machine clock for a workspace with a browser source and 5 minutes apart for one pulled only by API, so a later
   customer never moves this one. It refuses (exit 1, nothing written) when no browser slot is free between 06:00 and
   12:00, and names the workspaces outside that window. `mseo schedule status` lists every workspace's lane and slot;
   run generate again for any it marks stale. If an old daily test job is installed, remove it with
   `mseo schedule generate --workspace S --test --unload`; doctor fails while it is there.
5. Optional, before the first scheduled run: `mseo run weekly --workspace S --test` runs the job now with its
   records under `data/<folder>/_test/<date>/`. `mseo runs summary --workspace S --phase trial --since <first date>`
   scores the test runs (it passes with at least 4 and no system failure).
6. After two scheduled weekly runs and one monthly run:
   `mseo runs summary --workspace S --phase gate --since <date of the first scheduled run> --json`. Exit 0 is a pass.
   Exit 1 lists the failures the system could have fixed; a browser fallback counts as one. Fix them and score again
   from the date the fix shipped. Exit 3 means fewer than 2 weekly or 1 monthly outcomes so far.
7. For a calendar month: `mseo runs summary --workspace S --phase month --month YYYY-MM --json`. A five-week month
   needs five weekly runs. Open `TODO:` notes in the draft do not fail the month. Filling them is your step.

## 11. Releasing code to the scheduled jobs

The launchd jobs must not run from the checkout you edit: a `git pull`, a branch switch or a half-saved file would
change what the 06:00 job executes. They run a release, a venv built from one commit that nothing edits.

1. Commit what should ship, then `mseo release install` from the checkout (`--ref TAG` for a tag). It builds
   `~/.local/share/mseo/releases/<version>-<commit>/` from that commit and points `current` at it. Uncommitted edits
   are left out and the command says so. `--dry-run` shows the plan.
2. The first time only, with the release's own command (`~/.local/share/mseo/releases/current/bin/mseo`): seal every
   workspace (`workspace seal --all`), then write the plists again (`schedule generate --workspace S --load` for each
   workspace, which writes the weekly and monthly jobs, and `schedule watchdog --load`). The plists and the Chrome
   guard now name `current`, so later releases need neither step.
3. `mseo doctor --workspace S` fails on "scheduled jobs run a pinned release" or "Chrome guard runs from the pinned
   release" until step 2 is done for that workspace.
4. When a release changes the generated sandbox settings (its changelog or commit says so), existing seals stay
   current and keep the old settings: the seal check compares the file on disk with its own record, never with what
   this release would write. Re-seal each workspace to apply them: `mseo workspace seal --workspace S --pull-test`
   (Chrome connected in its profile), or `mseo workspace seal --all --pull-test`. `--approve` refuses here, because the
   settings change. The release that added mseo's state folder to the read denial (live-test row 14) is one.

For a change that is an open pull request, `mseo ship PR` from the checkout does the whole release: it merges main into
the branch, waits for CI, merges, installs the release, runs `workspace seal --all` and runs doctor on each workspace.
Running it is the approval to merge; `--dry-run` shows the steps. It stops at the first failure and names the stage;
after the fix, run it again and it continues. It needs `gh` signed in as the repository's owner. It does not write
plists (step 2) or run the pull test (step 4).

To go back, point `current` at the earlier folder: `ln -sfn <version>-<commit> ~/.local/share/mseo/releases/current`.

## 12. Publishing the public framework

The public repo carries the framework and nothing about any customer. It is written from one commit of your private
checkout, never pushed from it, so the private history (audits, pentest logs, run notes) never leaves the machine.

1. Once: clone the public repo next to the private one, and write `~/.config/mseo/export-deny.txt` (mode 600): one
   name per line, or `/regex/`, for everything the export cannot know on its own: customers' short names, your own
   name and GitHub user, local folder names. Workspace folder names and every `customer.json`'s identifying values
   are searched for without being listed.
2. `mseo release export --to <public checkout> --dry-run` searches every exported file. Any hit is listed as
   `file:line: value` (line 0 is the file's path, `None` a phrase wrapped across lines) and blocks the export; fix
   the file in the private repo, commit, run it again. The public checkout must have no uncommitted files, and the
   export stops when no workspace folder is found to search for.
3. `mseo release export --to <public checkout> --commit` replaces the public checkout's files with the export (files
   the framework dropped are removed) and commits them as `mseo <version>`.
4. Read the diff (`git -C <public checkout> show --stat`), then push it yourself.

Only the paths in `mseo/export.py` `EXPORT_PATHS` are exported: the package, templates, the workspace template,
tests, `lint/`, `bin/`, the runbook and the project files.

## 13. Set the schedule and the wake

`mseo schedule set --workspace S [--weekly DAY@HH:MM] [--monthly-days A-B] [--monthly-time HH:MM] [--dry-run]`
changes the requested weekly day and time (customer's clock) and the monthly window (days 1 to 28, Mac's clock), then
places the workspace in its lane again, reloads its plists and stores the slot. A browser-lane time before 06:00, or a
day with no free browser slot inside 06:00-12:00, is refused (exit 1) and nothing is written. If launchctl fails the
setting stays written and no slot is stored: run `mseo schedule generate --workspace S --load`. `mseo schedule status`
shows every workspace's times, the watchdog times and the wake.

`mseo wake show` compares the wake the schedule needs (10 minutes before the earliest job, every day) with the Mac's
`pmset repeat` wake. `mseo wake set` replaces it: it needs a terminal and asks for the Mac password through sudo
(`sudo pmset repeat wakeorpoweron`); `--dry-run` prints the command. `mseo doctor` (item `Mac wake scheduled`) and the
watchdog (`wake_missing`) say when it is missing. With FileVault on, a Mac that powers on after a power cut stops at the
login screen and the jobs do not run; keep the Mac on power with the lid open or a display attached. Every job holds
`caffeinate -i -w <pid>` while it runs.

Rollback to a release that does not know `schedule.monthly`: for each workspace that has it, run
`mseo workspace init SLUG --no-prompt --unset '$.schedule.monthly'` first.

## 14. Set up a customer from the page

1. `mseo setup handler install` once (needs a release: `mseo release install`). macOS asks once to let the applet control Terminal, and the browser asks once whether to open `mseo://` links with MseoLink. Without the handler, the page's Copy button gives a command to paste.
2. `mseo setup page --open` writes `<state>/setup/setup.html` (mode 0600) and opens it. `mseo setup show` prints the same steps in Terminal.
3. Fill in the non-secret values, then Review and apply. Terminal opens, lists every command with old and new values, and asks `[y/N]` once. Passwords, Google consent, Chrome sign-in and the Mac password (wake) are asked there, never on the page.
4. A link that did not come from this Mac's current page is refused with `not from this Mac's setup page`. Every apply writes the page again with a new key, so a plan runs once.

Store a secret without a pipe: `mseo secret set --workspace SLUG --source wordpress --prompt [--replace]`, `mseo alerts password --prompt [--replace]`, `mseo alerts heartbeat-url [--replace]`. They need a terminal and hide what you type.

## Removed

These are gone. Commands and fields that still name them fail with a usage error or a seal refusal.

- `mseo actions apply --confirm-pasted`, the `approved_changes.csv` file and the `approved_changes` Sheet tab: approved
  changes are applied through the Google Ads API (step 2).
- `mseo actions status` and its `applied_log` reading: each item's state comes from `apply`.
- `check: manual` on an account: seal and doctor refuse it. Use the API adapter, or a lister for a browser source.
- `mseo schedule generate --test --days N`: no daily test job is written. `--test` is accepted only with `--unload`,
  to remove an old one; run a test on demand with `mseo run weekly --workspace S --test`.
- The Ads Script apply path (`applyOne_`): the script now only writes the reporting tables used by the Sheet
  fallback.

## Set up report delivery

1. Write `~/.config/mseo/delivery.toml`: `agency_name = "AGT"` and `reply_to = "reply-to@example.com"` (use your own address; the example value is refused). Never put it in a repo.
2. Set the recipients: `mseo workspace init --workspace S --no-prompt --set '$.delivery.recipients=["owner@example.com"]'`, then `mseo workspace seal --workspace S --approve`.
3. After upgrading, re-seal every workspace once (`mseo workspace seal --workspace S`): the sealed settings gained deny rules and `data/months` is a record folder.
4. Send a test: `mseo report send --workspace S --month M --to-operator` (needs an approval first).

## Approve and send the monthly report

1. The job emails "mseo report ready". Read it, then at a terminal: `mseo report approve --workspace S --month M --by NAME [--send]`. Open the PDF path it prints, type the slug.
2. First time for a workspace: `mseo report send --workspace S --month M --to-operator`, read the test in Gmail web, the Gmail app and Apple Mail.
3. `mseo report send --workspace S --month M`. Check the Sent folder of the alerts account for bounces.

## A held report

`mseo report status --workspace S` says why. Fix it (`mseo auth google --workspace S`), run `mseo report pull --workspace S --month M`; the next firing re-checks. To send a report that says a source is missing: `approve --missing-ok`. After day 10 the watchdog shows `report_held` or `report_late`.

## An unknown send result

`report send` ended `unknown`: look in the Sent folder of the alerts account. If the message is not there, `mseo report send ... --resend-unknown`.

## The criterion 4 check in Chrome

`mseo report evidence --workspace S --month M --html ~/Desktop/evidence.html`, open it in Chrome, open each Google screen for the same dates (the page says where) and mark each row.

## Roll back report delivery

Git revert, then move out of each workspace `data/outcomes/*-delivery-*.json`, the run records whose `job_id` contains `-delivery-`, and `data/months/`.
