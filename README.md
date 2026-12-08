# mseo

mseo is the framework behind the monthly search strategy service. One codebase serves every customer, and the codebase
holds no customer data. Each customer lives in a private workspace repo under the workspaces root
(`~/Projects/mseo-workspaces/<slug>/` by default). Every command runs against one workspace at a time, inside a seal
that denies it access to the others.

It runs on macOS only. The scheduler is launchd, credentials live in the login Keychain, the sealed agent is Claude Code
with its sandbox, and the browser pulls drive Chrome through Claude in Chrome. It needs Python 3.12 or newer, managed by
uv.

Each week, for each customer, it pulls Google Ads, Search Console, GA4 and Business Profile through Google's APIs.
Before it pulls, it checks that each API credential works and was authorized by the expected Google account. Chrome is a
fallback, used only when an API is disabled or out of quota, and each use is recorded. In that case Google Ads data
comes from the account's own report script and a Sheet. After the pulls it assembles the week file, audits the Ads
account against tracking and ten data checks, proposes a numbered batch of Ads changes and writes the week report, which
lists the batch. The operator approves or rejects each change at a terminal, and mseo applies the approved ones through
the Google Ads API, each with a stored undo.

Each month it writes the customer report, scores AI visibility and audits the site. For content, it picks a post recipe,
fills a template, runs the pre-publish gates (variation, E-E-A-T, claims, links, wording, duplicates, schema) and
publishes to WordPress or as a Business Profile post.

## Layout

| Path | Holds |
|---|---|
| `mseo/` | the package: one module per command group (`ads/`, `content/`, `adapters/`, `browser/`, `runner/`, `site_checks/`, `cms/`) |
| `mseo/schema/` | JSON Schemas for `customer.json` (v2), run records, week files, outcomes, batches and approvals |
| `templates/posts/` | post recipes (`recipes.json`), 8 article and 6 Business Profile templates, the variation rules (`README.md` there) |
| `templates/ads/` | the Google Ads report script and the seed negative-keyword lists |
| `workspace-template/` | what `mseo workspace new` copies: `customer.json`, `facts.json`, `RULES.md`, empty data folders |
| `docs/runbook/operator-steps.md` | the steps that need a human with the customer's logins |
| `docs/security/`, `docs/history/`, `docs/designs/` | audits, pentest runs, design notes and history: in the operator's private repo only, never in the public export |
| `tests/` | the suite; `tests/workspaces/` holds two synthetic customers (`fx`, `fy`) and no real values |

## What you need

Every operator brings their own accounts. Nothing in this repo is shared between operators.

- A Mac that stays on (the weekly jobs run at night through launchd), with git, Chrome (headless, for the monthly
  PDF only), Python 3.12+ and uv.
- Claude Code, signed in. The monthly report's sentences come from one `claude -p` turn that loads no tools. Every
  pull goes through an API; no pull uses Chrome or a browser agent.
- Your own Google Cloud project with a Desktop app OAuth client, for `mseo auth google` (Search Console and GA4), `mseo
  auth google-ads` and `mseo auth google-business`. The weekly run needs these credentials. A missing or revoked one
  stops that source (or the whole run, for Google Ads, GA4 and Search Console). It does not fall back to Chrome.
- For each customer: access to their Google accounts from a Google identity you control, and a WordPress application
  password if you publish to their site.
- An email account to send alerts from (SMTP) and a heartbeat monitor URL (runbook step 5). A PageSpeed Insights key
  when the workspace has a site (step 6). Optional: OpenSEO for rankings and an IndexNow key (steps 7 and 8).

## Install

```bash
git clone <this repo> ~/Projects/mseo && cd ~/Projects/mseo
uv sync --locked
uv tool install ~/Projects/mseo
```

There are two ways to run a command:

- `mseo ...` (the installed tool) for everyday commands from any folder.
- `bin/mseo ...` from this checkout for `workspace seal`, which builds the locked venv the sealed agent runs in. The
  installed tool refuses that step and says so.

After `git pull`, run `uv tool install --reinstall ~/Projects/mseo` so the installed tool matches the checkout.

## A new customer, start to finish

1. `mseo workspace new <slug>` creates the workspace repo from `workspace-template/`.
2. `mseo workspace init <slug>` asks for every unfilled value in `customer.json`, one at a time in file order, and
   checks each answer against the schema. `cms.site` is copied from `business.site`. Wording rules are plain phrases (or
   `/regex/`), as many as you like, each with an optional replacement. It stores the WordPress application password in
   the Keychain (or skips it for later), asks for the Ads report Sheet ID (not when `accounts.google_ads.adapter` is
   `api`, since the Google Ads API reads no Sheet), offers the optional keys, points the identity's Chrome profile
   downloads at `data/inbox`, then runs doctor. Doctor runs only once no placeholder is left. You can quit at any point
   and run it again; it asks only for what is still missing. `--set PATH=VALUE` changes one field later and `--unset
   PATH` removes an optional one. `--answers FILE` fills the non-secret fields from JSON for a scripted setup (secrets
   always prompt), and `--no-prompt` never asks. It exits 0 when doctor passes, 1 when a doctor check failed, and 3
   while values or credentials are still missing. The Google API credentials come from the `mseo auth` commands
   (API-first setup, below), not from this wizard.
3. Fill `facts.json` (only claims the business confirmed in writing) and `RULES.md`. Industry vocabulary, claim patterns
   and brand names live in `customer.json`, never in this repo. `mseo lint vocabulary` fails the build if they leak in.
4. List every folder outside the workspaces root that holds this or any other customer's data in
   `~/.config/mseo/deny-read.txt`, one path per line. The seal denies them to the agent.
5. `cd ~/Projects/mseo && bin/mseo workspace seal --workspace <slug>`. The seal writes the workspace's
   `.claude/settings.json`, refuses any browser source (`api: false`, `adapter: browser` or `export`), and runs the
   report agent's exact command once to prove it loads no tools and no MCP servers. It records the result as
   `agent_posture` in `.mseo/seal.json`; STRICT and PULL need it to have passed, and seal signing (`auto`) signs on it.
   There is no pull test and no pull settings file. Never edit either file by hand; re-seal instead.
6. `mseo doctor --workspace <slug>` checks the config, the credential, the identity, the installed tools and the week's
   preflight. It lists every unfilled placeholder until the config is complete.
7. API-first setup (the section of that name below): every Google source on `adapter: api`, the three `mseo auth`
   commands, then `mseo workspace seal --workspace <slug> --approve`.
8. Runbook steps 1 and 4 to 8: the Ads report script and Sheet (the Google Ads fallback), the Business Profile grant,
   alerts and heartbeat, the PageSpeed and IndexNow keys, the AI visibility prompts.
9. Run `mseo client validate --workspace <slug>` until it exits 0.
10. `mseo schedule generate --workspace <slug> --load` installs the weekly job, the monthly report job and, only while
    some source is on a browser adapter, the sign-in check the day before the weekly slot. It stores the workspace's
    slot in the operator's state folder (`schedule/slots.json`, never in the workspace): the lowest free one, 90
    minutes apart in the browser lane on the machine clock and 5 minutes apart in the API-only lane, so adding a
    customer never moves the others. It refuses when no browser slot fits 06:00-12:00. `mseo schedule status` shows
    every workspace's lane and slot; `mseo doctor` counts the browser lane. `mseo run weekly` runs the weekly job by
    hand.

The setup page covers most of these steps from one place. It does not cover `facts.json`, `RULES.md`, the deny
list, the keys and grants of step 8, or `client validate`. `mseo setup page --open` writes a local page that shows
each workspace's ten setup steps and whether each is done. Fill in the non-secret values, then Review and apply:
Terminal opens, lists every command with its old and new values and asks once. Passwords, Google consent and the Mac
password are asked in Terminal, never on the page. `mseo setup show` prints the same steps, and runbook section 14
has the one-time handler install.

Never open Claude Code inside a workspace folder: an interactive session there has Bash and can read the login
Keychain, where every customer's credentials live (operator decision D1, 2026-11-28). Sealed workspaces are API-only.
The only agent a scheduled run starts writes the monthly report's four sentences, with no tools and no MCP servers
(`claude -p --settings <workspace>/.claude/settings.json --strict-mcp-config --tools ""`), and each seal proves that
once and records it as the agent posture. A proof that could not run (a timeout, no init event, no CLI) is tried once
more; if it still cannot run, the seal exits 3 and writes nothing, so the previous seal stays. An older seal on a workspace that still has a browser source is not current
either: every seal check names the source and the edit (`adapter: api`), so the weekly job ends `seal_blocked` and never
starts Chrome.

## The weekly run

`mseo run weekly` first checks that the login Keychain can be read: it reads the workspace's Google credential
(`mseo.<slug>.google_oauth`, which the run reads anyway) and discards the value at once, because a locked Keychain
still answers a lookup of an item's name. A locked Keychain ends the job `refused` with `keychain_locked` before anything else runs. It then checks the pull seal
and runs the run-start API checks. For each enabled API source, it checks that
the credential is present and refreshes, that its recorded consent email matches the expected Google account, and that
the API can read the configured account. If a required source (Google Ads, GA4, Search Console) fails, the job ends
`refused` with `precheck_failed` before anything is pulled. An optional source (Business Profile) that fails is skipped
with its check's class.

The job then pulls each Google source by API, before the browser lock is taken. There is no browser fallback: an API
that answered `api_disabled` or `quota` stops the run with `api_unavailable`. Any other API failure (a missing or revoked credential, no access, another account's data, a 5xx)
stops that source with its own class. Sources on a browser adapter still take the browser lock and the Chrome sign-in
check. Rankings and then AI visibility are pulled last, after the browser lock is released.

Before the week is built, every required source needs an `ok` or `empty` record from this job; a record landed by an
earlier run that day also counts. If one is missing, the job ends `refused` with `stale_required` and writes no week
file. Otherwise it assembles the week file, proposes the Ads batch when Google Ads ended `ok`, and writes the week
report. The report lists the batch with its approve, reject and apply commands and ends with a "Missing this week" list.
When the tracking gate fails, the batch holds only the conversion setting repairs that make each lead count once
(`conversion_setting` items: GA4 imports and Smart campaign call taps to secondary, call actions to one per click
and at least 60 seconds); the other changes wait until the gate passes. With nothing mseo can repair, no batch is
written and the report names the failed check.

**Every report uses pulls from a single day.** A job's week file and report use only pulls made on the job's own local
day. Each source shows that day's newest good pull, whichever run of the day made it. The first job of a day pulls every
source again, even when a record for that week already exists. A re-run later that day (`mseo run weekly --workspace
<slug> --unscheduled`) keeps the sources an earlier run that day already landed and pulls only the rest. A source that
no run that day could pull is shown as not available, with the reason; a pull from an earlier day is never shown in its
place.

OpenSEO rankings follow the same rule. When the last rank check is from before the week's last day, the pull starts a
live check (paid, inside openseo-client's weekly budget) and waits up to 150 minutes for it. OpenSEO is pulled after the
job releases the browser lock, so a slow check never holds the browser other jobs are waiting for. The Sunday 19:00
openseo job (`openseo-schedule`) normally runs that week's check first, so Monday's pull rarely needs one. If that check
cannot run, the rankings are marked incomplete with both dates and the reason.

The report's `data:` line names the day and the job that assembled it. A report rebuilt by hand with `mseo week
assemble` and `mseo week report` uses the latest record per source and says so on that line. `mseo week report
--test-day DAY` shows the report a test job wrote, without changing it.

A browser pull gets one fresh try in the same job when the agent reads the wrong element for the account, cannot find
the report's totals, leaves no export, saves no account snapshot, or exports totals that moved since its page read (the
last day of a week still settles). Both attempts are recorded. A missing browser or identity, or a page from another
account, is not retried. The sign-in check also runs once more when the agent breaks its one-tab rule. When the Scripts
Sheet lists no Smart campaign row while Smart campaign conversion actions are enabled, the Ads totals come from the
Report Editor, even if other campaigns have rows. Before it reports no export, the pull waits up to 60 seconds for a
download Chrome is still writing.

A source that fails gets a failure class on its run record, and the class decides what happens next:

| Effect | Classes | What the job does |
|---|---|---|
| Stops the run | `identity_mismatch`, `seal_blocked`, `keychain_locked`, `precheck_failed`, `api_unavailable`, `stale_required` | Pulls nothing more (`stale_required`: writes no week). Data pulled before the stop is kept. |
| Stops one identity | `login_expired`, `agent_login`, `browser_not_connected`, `identity_unconfirmed` | Skips every source that signs in as that Google account. Other accounts and the rankings still pull. |
| Skips one source | `no_access`, `page_changed`, `account_unproven`, `config_mismatch`, `agent_error`, `crash`, `budget_exceeded`, `unchecked`, `api_auth_failed`, `api_no_access` | Moves on to the next source. |
| Recorded only | `fallback_used` | The source was pulled through the browser; it counts against the run score. |
| After the pulls | `report_email_failed` | The week and its report are written, but the report email did not send: the job is `partial` and alerts at once. |

Each class is fixed either by a person (an expired login, a missing grant, a changed account ID) or by the system (a
page layout change, an agent error). `docs/runbook/operator-steps.md` lists the command for each class a person fixes.

The outcome in `data/outcomes/<job>.json` says how the job ended:

| Status | When | Exit |
|---|---|---|
| `ok` | every enabled source pulled | 0 |
| `partial` | at least one source skipped, nothing stopped, or the report email did not send (`report_email_failed`) | 1 |
| `failed` | a Google account could not be confirmed or its login expired | 1 |
| `refused` | a wrong account was signed in, a required source failed its run-start API check (`precheck_failed`), or a required source has no fresh record (`stale_required`) | 1 |
| `refused` | the seal is out of date (`seal_blocked`) or the login Keychain is locked (`keychain_locked`): the job never started | 3 |

A `failed` or `refused` job emails its alert before it exits. The watchdog emails `partial` runs and jobs that never
finished. A watchdog pass exits 0 when it ran and sent what was due, whatever it found, and 3 when it could not run. A
weekly job that writes its report (test runs included) emails the report to the alerts address, with the job's
status in the subject, before it sends any alert. The outcome's `report_email` says `sent` or why not. A report that
did not send is `report_email_failed`: the job ends `partial`, exits 1 and alerts at once. If the alert fails too (the
same mail server is down), its error joins the outcome's `error` and the exit stays 1; the watchdog and the heartbeat
are the backstop.

**Failure classes made loud.** Every failure that used to pass quietly now has a class, an exit code and an alert:

| Class | Job | Exit | Outcome field | Alert channel |
|---|---|---|---|---|
| `report_email_failed` | weekly | 1 | `sources._job`, `report_email` (why), `job_detail` | email at once (the same mail server may fail it: then the `error` says so); watchdog |
| `report_held` | monthly (delivery part) | 1, on every firing while the report is held | the delivery outcome's `sources._job` and `delivery.status` `held`, `delivery.why` | email to the operator once, when it is first held; watchdog `report_held` |
| send `not_sent` or `unknown` | `mseo report send`, then each monthly firing | 3 at the terminal, then 1 from `mseo run monthly` | the delivery outcome's `delivery.status`; the monthly exit reads the send record (`failed`, `sending`, `unknown`), and a test send (`--to-operator`, `delivery.test` true) never changes it | the terminal; watchdog `report_send_unknown` or `report_late` |
| `ready` (not a failure) | monthly (delivery part) | 0 | `delivery.status` `ready` | email to the operator: "ready, waiting for your approval" |
| `keychain_locked` | weekly and monthly, at run start | 3 | `sources._job`, `error` | a macOS notification (slug and class only; it needs no Keychain); for a weekly or monthly job the watchdog emails the outcome once the Keychain is unlocked. A `--test` run gets the notification only: its outcome is under `data/outcomes/_test/`, which the watchdog does not scan |

`keychain_locked` comes from `security find-generic-password -w` exiting 36 (errSecInteractionNotAllowed): under
launchd a locked login Keychain cannot show its unlock prompt. A read that gets no answer within 10 s (an unlock
dialog nobody answers) is `keychain_locked` too; a workspace with no Google item is not. The job posts no email because the alerts password is in the same Keychain.
Unlock the Mac's login session, then run the job again (`mseo run weekly --workspace S --unscheduled`).

**Warnings before the run.** Every watchdog pass, the last one at 03:00, checks what the run needs without opening a
browser: the pull seal, the weekly token budget, the Chrome profiles and their download folder, and the Ads Sheet ID
(unless Google Ads is on `adapter: api`). A
problem is emailed as "would block the next weekly run" with the reason. The run-start API checks need the Keychain, so
the watchdog does not run them; the job itself does. While a source is on a browser adapter, `mseo doctor --workspace S
--sign-in` runs the day before the weekly slot and checks that each Chrome profile is still signed in to the right
account. `mseo doctor --workspace S --live` runs the full account check on demand.

**A security field changed.** Editing a sealed field in `customer.json` (an account ID, the identity) or the facts file
stops the next run until you run `mseo workspace seal --workspace S --approve`, which shows the change and re-seals. If
the agent settings did not change, it keeps the earlier live test result. Fields that are not sealed, such as the
schedule or the wording rules, never stop a run.

**The monthly job.** `mseo run monthly --workspace S [--month YYYY-MM]` writes the previous month's report draft to
`data/reports/<month>.md`, with `TODO:` notes where a person's sentence belongs. `schedule generate` installs it with
the weekly job, and it fires at 07:00 on days 2 to 15 (change both with `mseo schedule set --monthly-days A-B --monthly-time HH:MM`). It does nothing until every week of the month has a week file,
then writes the draft once. On the window's last day (15 by default) it writes the draft whatever is missing, with one exception: a required source
(Google Ads, GA4, Search Console) whose newest `ok` record ends more than 8 days ago always stops it. The job then ends
`failed` with `stale_required`, fires again the next day and alerts at once. A report already in
`data/reports/<month>.md` is never overwritten; the outcome is `partial` with "draft already exists, not overwritten".
The job exits 0 when the draft is complete or there was nothing to do, 1 when a week or a source is missing or the
wording needs a fix, and 3 when the job failed (no week file touches the month, or a required source is stale).

**Report delivery.** A workspace with `delivery.recipients` (1 to 5 addresses, sealed) also gets the delivery part of the
monthly job. From day 5 of the next month it pulls the exact calendar month by API (`mseo report pull`, files in
`data/months/`), has a sealed agent with no tools write four sentences (`mseo report draft`; every number in them must be a
figure mseo printed), builds the customer version and emails the operator "ready, waiting for your approval" (or "held", once,
with the reason; the target is delivery by day 10). A held report, or a send that failed or ended unclear, makes
`mseo run monthly` exit 1 on every firing until it is fixed; a ready report waiting for approval exits 0. The monthly
job first checks the login Keychain as the weekly job does: a locked one writes a `failed` monthly outcome with
`keychain_locked`, posts the notification and exits 3, and the next firing drafts as usual. A firing with nothing to do
(the draft written, and the delivery part approved, sent, not yet due or without recipients) does not check. The
watchdog stops reporting a locked monthly outcome once a later job's outcome shows the Keychain was readable, or once
the month has nothing left to do. Nothing reaches a customer until the operator runs, at a terminal,
`mseo report approve --workspace S --month M --by NAME` (prints everything, asks for the slug, binds the text, HTML and PDF
hashes, subject, From, Reply-To, recipients and seal) and `mseo report send` (first `--to-operator` as a test). A
month already sent goes again only as a correction: `report approve ... --correction --reason TEXT` marks the subject
"Corrected:" and names the earlier send's day; the reason stays in the records. The
approval, the approved copies and the sent record live in `~/.config/mseo/approvals/<slug>/reports/<month>/`, outside the
workspaces. Operator settings are in `~/.config/mseo/delivery.toml` (`reply_to` required, `agency_name` default `AGT`);
`MSEO_DELIVERY_CONFIG` moves it for tests. `mseo report status` shows where each report stands and `mseo report evidence
--html PATH` writes the page for checking every figure against Google's own screens.

**What the customer version shows beyond the figures.** The AI answers section lists the questions where AI answers
named the business ("named in 2 of 3 answers") and those where they named other businesses but not it, read from each
weekly run's `answers.csv` while it still matches its hash. Content lists what was published, what is waiting on the
customer's go-ahead (`mseo content log ... --status shared --shared-on YYYY-MM-DD`) and what is scheduled. Site health
lists the pages checked and each finding in plain words. The plan holds at most five items, each with what, why and how
it is measured: the operator's own first (`mseo report add-plan --workspace S --month M --what .. --why .. --measure ..`),
then site fixes, content, AI gaps, drafts and open ad changes. Notes carry what the figures call for (no Business
Profile tracking; visits up while key actions fell) and the operator's (`mseo report add-note --text ..`). Both add
commands run the customer text gate first and take `--dry-run`; `mseo report extras` lists them and `--clear` removes them.

**Test mode.** `mseo run weekly --workspace S --test` runs the same job, but everything it writes goes under
`data/<folder>/_test/<date>/` (runs, outcomes, weeks, reports), so production weeks are never touched. Chrome's
`data/inbox` and the content log are shared. Test runs are started by hand; no launchd job runs them any more. A test
plist left from an older install fails `mseo doctor`. Remove it with `mseo schedule generate --workspace S --test
--unload`.

**Scoring the trial and a month.** `mseo runs summary --workspace S --phase trial --since YYYY-MM-DD` lists every test
run since that day and each source that went wrong, with its class and who fixes it. It passes with at least 4 test runs
and no failure the system could have fixed. `--phase month --month YYYY-MM` needs an outcome for every weekly slot in
the month (4 or 5) and the monthly draft. `--phase gate --since YYYY-MM-DD` scores the production weekly and monthly
outcomes since that day. It passes with at least 2 weekly outcomes, 1 monthly outcome and no failure the system could
have fixed, including a browser fallback. A failure a person must fix, such as an expired login, never counts against
any phase. Exit codes: 0 pass, 1 fail, 3 not enough runs yet to decide.

## API-first setup for a workspace

Every Google source pulls through its API. Google Ads, GA4 and Search Console are required; Business Profile is
optional. Seal and doctor refuse a workspace that still puts a source with an API adapter on `adapter: export` or
`adapter: browser` (unless its account sets `api: false`), or that sets `check: manual` on any source. Each problem is
printed with the field and the edit. The examples use the workspace `acme`.

One-time Google Cloud setup, shared by every workspace:

1. Create a project (or reuse one) and enable the **Google Search Console API**, the **Google Analytics Data API**, the
   **Google Sheets API**, the **Google Ads API** and the Business Profile APIs.
2. Under APIs & Services > OAuth consent screen, set the app to **External** and publish it to **In production**. A
   consent screen left in Testing issues refresh tokens that expire after 7 days. The app does not need Google's
   verification for this; the consent page shows an "unverified app" warning that you click through once.
3. Under Credentials, create an OAuth client ID of type **Desktop app** and download its JSON.

Per workspace:

1. Put every Google source on the API. The adapter is a sealed field:

   ```bash
   mseo workspace init acme --no-prompt \
     --set '$.accounts.google_ads.adapter=api' --set '$.accounts.ga4.adapter=api' \
     --set '$.accounts.search_console.adapter=api' --set '$.accounts.business_profile.adapter=api'
   ```

   Set any `accounts.<source>.check: manual` back to `auto` the same way.
2. Authorize each credential. Each command prints a consent URL. Open it in Chrome as the Google account the workspace
   expects and tick every box. mseo listens on 127.0.0.1 (on a port the system picks), asks Google for the consenting
   account's email (`openid email`) along with the API scopes, and stores the email (`consent_email`) and the granted
   scopes with the refresh token in the Keychain. A consent by any other account is refused (exit 1) and nothing is
   stored. The expected email is `identity.email`, or the account's `identity_override.email`. GA4 and Search Console
   share one credential, so their expected emails must agree.

   ```bash
   mseo auth google --workspace acme --client-file ~/Downloads/client_secret_....json
   mseo auth google-ads --workspace acme --client-file ~/Downloads/client_secret_....json --customer-id <10-digit id>
   mseo auth google-business --workspace acme
   ```

   `mseo auth google` stores `mseo.acme.google_oauth` (Search Console and GA4); a later run without `--client-file`
   reuses the stored client. `mseo auth google-ads` stores `mseo.acme.google_ads_api` and always needs `--client-file`
   and `--customer-id`. Add `--login-customer-id <manager id>` when the account is reached through a manager account. No
   developer token is needed. `mseo auth google-business` stores `mseo.acme.google_business_api` and reuses the client
   already stored for Business Profile or Google Ads unless you pass `--client-file`. Every auth command takes
   `--dry-run`.
3. `mseo auth status --workspace acme` lists each credential's Keychain item, its consent email (or "not recorded") and
   its scopes, without a network call. A credential stored before consent emails were recorded fails the run-start
   check; run its auth command again.
4. `mseo workspace seal --workspace acme --approve` shows the changed sealed fields and re-seals. It refuses while any
   source breaks the rules above.
5. Run `mseo client validate --workspace acme` (below) until it exits 0.
6. `mseo schedule generate --workspace acme --load`.

A source on the API needs no browser lock, sign-in check or account snapshot, and `mseo pull --source <source>` uses the
API too. It writes the same files and columns as the export adapters, with two differences. The countries table holds
the API's three-letter codes (`usa`), not country names. The page totals file is not saved, so `shadow compare` reports
"no page totals" for these sources. The Search Console "Search generative AI" report has no API, so a source on the API
does not pull it, and its run record says so. The Google Ads API pull runs the Ads Script's ten queries and writes the
same tables (`campaigns.csv` through `budgets.csv`), plus the resource names that `actions apply` needs. It also reports
Smart campaigns, so the totals need no Report Editor pull.

A revoked or expired token shows up as `api_auth_failed`. A Google account that cannot see the site, property or account
shows up as `api_no_access`. On a required source the run-start check catches both, and the job ends `refused` with
`precheck_failed`. The alert names the auth command to run again.

### `mseo client validate`

`mseo client validate (--workspace acme | --all) [--json]` answers one question: is this customer ready for an API-first
weekly run? It writes no seal and no record, and it is safe to run at any time. It prints three sections:

- `config`: the seal's rules, checked without writing a seal.
- `doctor`: every `mseo doctor` check, including the setup checks (`heartbeat_url` set, the PageSpeed Keychain item
  `mseo.acme.pagespeed` when the workspace has a site, the weekly and monthly plists installed and no test plist) and,
  with the Keychain in reach, the run-start API checks, which make live calls.
- `ads_write`: when Google Ads is enabled, a write probe. It sends a `validate_only` budget update that sets an enabled
  campaign budget to its current amount, so nothing changes, and proves the credential may write.

It exits 0 when every check passes, 1 when any fails, and 3 when the workspace cannot be opened. `--all` checks every
workspace under the root and exits with the worst code.

## Signing off Ads changes

The weekly run writes `data/batches/<batch_id>.json`, and the week report lists its items. Each decision needs a
terminal on stdin (an agent session cannot approve), is recorded under `~/.config/mseo/approvals/`, and is final for
that item:

```bash
mseo actions approve --workspace acme --batch <batch_id> --items 1-3 --by <name>    # or --all
mseo actions reject  --workspace acme --batch <batch_id> --items 4 --reason "budget review with client" --by <name>
mseo actions apply   --workspace acme --batch <batch_id> --dry-run
mseo actions apply   --workspace acme --batch <batch_id>
mseo actions undo    --workspace acme --change <batch_id>-<n>-<k>
```

`apply` reads each target, checks it has not drifted, validates the operations with Google (`validate_only`), applies
them, re-reads them and writes one change record per operation to `data/changes/`. `undo` writes a one-item batch that
you approve and apply like any other. `docs/runbook/operator-steps.md` step 2 has the details.

## Commands

| Group | Commands |
|---|---|
| Workspace | `workspace new\|init\|seal\|signing`, `setup show\|page\|apply`, `setup handler install\|uninstall`, `doctor`, `client validate`, `secret set`, `auth google\|google-ads\|google-business\|status`, `identity profile\|check`, `capture verify` |
| Weekly data | `pull --source search_console\|ga4\|google_ads\|business_profile\|open_seo\|ai_visibility`, `run weekly\|monthly`, `runs summary`, `week assemble\|report`, `schedule generate\|set\|status\|watchdog`, `wake show\|set`, `watchdog`, `heartbeat`, `alerts password\|heartbeat-url`, `lock run`, `shadow compare` (optional: a week file against the totals the report pages showed) |
| Google Ads | `ads script install`, `ads tracking`, `ads audit`, `actions propose\|approve\|reject\|apply\|undo` |
| Content | `content recipe\|new\|check\|lint\|wording\|dupes\|topics\|approve`, `content log article\|gbp`, `publish`, `loop verify-live\|measure` |
| Site and reports | `wp verify\|post-create\|page-create\|snippet-deploy\|schema-deploy\|posts-refresh`, `site audit\|indexnow`, `ai-visibility prompts\|run`, `report monthly\|pull\|draft\|show\|approve\|send\|status\|evidence` |
| Framework | `lint customer-strings`, `lint vocabulary`, `release install\|status\|export`, `ship` (one PR from open to running in the scheduled jobs), `time log\|summary` (the operator's minutes per customer per ISO week against the 2-hour target) |

`mseo <command> --help` documents each one. Exit codes: 0 pass, 1 a check failed, 2 already exists, 3 could not run (bad
config, workspace mismatch, path escape, stale seal, missing credential, usage error). `--json` prints the result as
JSON on stdout. Errors go to stderr.

## Environment

| Variable | Meaning (default) |
|---|---|
| `MSEO_WORKSPACES` | root of the workspace repos (`~/Projects/mseo-workspaces`) |
| `MSEO_HOME` | the framework checkout the seal builds (this checkout) |
| `MSEO_OPERATOR_DENY` | the operator's deny list (`~/.config/mseo/deny-read.txt`) |
| `MSEO_STATE_DIR` | locks, runner state, the stored schedule slots and the operator's time entries (`~/.local/state/mseo`); absolute, outside the workspaces and the framework. The seal records it: moving it makes every seal stale until re-sealed, and doctor checks the plists name the same folder |
| `MSEO_ALERTS_CONFIG` | SMTP and heartbeat settings (`~/.config/mseo/alerts.toml`) |
| `MSEO_TODO_CONFIG` | the operator's to-do list, optional (`~/.config/mseo/todo.toml`; runbook section 2) |
| `MSEO_LAUNCH_AGENTS` | where `schedule generate` writes plists (`~/Library/LaunchAgents`) |
| `MSEO_TEMPLATES` | an alternative `templates/` folder |
| `MSEO_PSI_KEY` | PageSpeed Insights API key for `site audit` (the default name in `site_audit.psi_key_env`); scheduled jobs set it from the Keychain item `mseo.<slug>.pagespeed` |
| `MSEO_AI_CHECK_CMD` | a command that answers an AI visibility prompt, for `ai-visibility run` |
| `MSEO_OPENSEO_CMD` | the OpenSEO client binary (`~/.local/bin/openseo-client`) |
| `MSEO_AGENT_MODEL` | the model browser pulls run on (`sonnet`) |
| `MSEO_LIVE_TEST_MODEL` | the model the seal's live test runs on (`sonnet`; haiku skipped rows) |
| `MSEO_TODAY`, `MSEO_NOW` | pin the date or clock for tests and replays |

## Developing

- Run `git config core.hooksPath .githooks` once per clone. The pre-commit hook runs the four gates below.
- Gates: `uv run pytest -q`, `uv run ruff check mseo tests`, `mseo lint customer-strings` (fails on any value from a
  real workspace's `customer.json`, so it proves nothing on a machine with no workspaces) and `mseo lint vocabulary`
  (fails on industry terms from any workspace's config). CI runs the same four plus gitleaks over the full history.
- Tests use the `fx` and `fy` fixtures under `tests/workspaces/` and never a real customer value.
- `.claude/settings.json` at the repo root is the sandbox for Claude Code sessions in this checkout. It denies the
  workspaces root and the Keychain, so development never reads customer data.
- Security audits and pentests live under `docs/security/`. `docs/README.md` explains the docs folders.
- Releases are described in `CHANGELOG.md` in terms of what the software does. The version is in `pyproject.toml`.

## License

MIT, see `LICENSE`.
