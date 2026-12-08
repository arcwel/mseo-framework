# Changelog

Releases list what the software does, not the commits that got it there.

## 1.3.1 (2026-12-07)

### Weekly report
- The report lists only campaigns that are on and showed ads this week or last, and says which it left out. Account
  checks and proposed changes also skip paused campaigns and paused ad groups.
- Changes of the same kind are grouped into one action. All blocked search terms, for example, form a single item that
  lists the terms.
- Optional: with `~/.config/mseo/todo.toml`, the weekly job files a to-do for each decision in the operator's own
  to-do list, and the report links to it instead of printing the approval commands. Without the file the report
  prints them as before. Closing a to-do never approves anything.

### Reliability
- An Ads batch no longer asks for changes that cannot apply: no negative keywords on Smart or Local Services
  campaigns, none a campaign already has (the API pull now reads them), no second budget raise judged on a week from
  before the first, and no change that was already refused once.
- A rankings call that times out no longer crashes the OpenSEO pull. A free call is tried once more; a paid rank check
  is never started twice.
- mseo keeps a record ledger outside the workspace, in `~/.config/mseo/ledger`: an entry for every run record and
  outcome it writes, with the file's hash, and a MAC when the workspace's seals are signed. Once the ledger has
  started, the watchdog, the weekly and monthly readers and `mseo runs summary --phase gate` count only the files the
  ledger shows mseo wrote, so a back-dated `ok` outcome or record written by hand no longer hides a failure or passes
  the gate (pentest 2026-11-26 F5 and F6). The first weekly job after the upgrade starts the ledger, grandfathering
  every file already there; `mseo ledger start --dry-run` lists them first. New commands: `mseo ledger start`,
  `check`, `reconcile` and `accept`. `mseo doctor` has a "record ledger" line.
- The customer report can be drafted, approved and built by the monthly job after a conversion setting was changed
  through an approved batch. Before, such a change stopped it with an error.
- `mseo lint customer-strings`, `mseo lint vocabulary` and `mseo release export` also find a customer's name, phone or
  account number written with HTML entities (`&amp;`), JSON escapes (`\u0026`, `\n`) or URL encoding (`%26`).

### Sandbox read scope (audit 2026-11-22 H2 and M1)
- A seal now limits what the agent's commands can read to its own workspace and the framework it runs. Everything
  else under the home folder, `/Users` and `/Volumes` is refused, including files no rule names (`~/.ssh`, other
  repos). Seals are written as `mseo.seal/3`.
- Adding or removing a customer no longer changes any other workspace's settings or seal. `mseo workspace new`
  leaves allow-list seals alone.
- A seal records the Claude Code version and refuses one older than 2.1.285. `mseo doctor` warns when Claude Code
  changed since the seal, and when a workspace still has a deny-list seal from before this release.
- `mseo workspace sandbox --workspace SLUG` prints every path a seal would deny or allow, without writing anything.
- The live agent test gains rows 15 and 16 (a canary under the home folder that no rule names, read with `cat` and
  with the Read tool), and a failed row 6 or 7 lists the paths the sandbox refused.
- Upgrade: run `mseo workspace seal --all` once. A deny-list seal keeps working until it is re-sealed.

### Fixes from the 2026-12-07 pentest
- The content gates ignore characters a page does not show (zero-width space, soft hyphen, word joiner), so a
  phrase split by one fails like the whole phrase.
- A line of customer text over 2,000 characters is refused without being read, and a sentence over 300 characters is
  refused at once. Before, one very long line could stall the command for tens of seconds.

### Fixes from the 1.3.0 security audit
- `mseo release install` builds with a pinned build backend: hatchling and each package it needs are held to one exact
  version, the lock records them, and uv gets a short list of environment variables instead of the operator's whole
  environment.
- A broken character in one workspace's records no longer stops the watchdog: the alert email is sent, the state is
  saved and the heartbeat still pings.
- A link planted inside a workspace no longer redirects a write. This covers the write test of `mseo doctor`, the
  result file of `mseo content check`, the content log's lock, the job log and the live test's canary.
- The content gates read a draft the way the page will show it, so a phrase split by an empty comment, bold or link
  marks fails like the whole phrase. A link written `//host/path` fails the links gate and is never published as a link.
- The weekly email shows a command box only for commands mseo wrote itself, and a link to another site shows its
  host. `mseo ads tracking` removes control characters a site put in a check's detail.
- Customer text may link only the customer's own site and a short list of Google pages (maps, `g.page`, the review
  form). Bare addresses written as an IP number, a punycode name or next to an underscore are examined like any other.
- An address written with `=?` is refused as a report recipient, in the customer file and in the delivery settings.
- The state folder, locks, logs, alert state and launchd plists are private to the operator (0700 and 0600), and
  existing ones are corrected when next written.
- A Keychain write quotes the service and account, and the alert settings' `from` must be one plain address.
- Google sign-in ignores a local request without the expected state instead of failing.
- The setup page lists only folders whose name is a valid workspace name, escapes every stored value, and
  `mseo setup apply` refuses a plan whose values would be shown differently from what runs.
- `site_audit.psi_key_env` must end in `_KEY` and mean nothing else to the system (`MSEO_PSI_KEY`, the default,
  still works).
- When upgrading: an approved report or note with a Google link outside the short list (for example
  `google.com/search` or `business.google.com`) is now held at send, and the alert settings' `from` must be a bare
  address (`ops@example.com`, not `Name <ops@example.com>`). `mseo doctor` reports a `from` it refuses.
- `mseo release export` finds a `+1` phone written without the country code and keeps phone-shaped hits the
  repository check reports.

## 1.3.0 (2026-12-06)

### Customer report detail
- The AI answers section lists the questions where AI answers named the business and those where they named other
  businesses but not it. Content lists what was published, what is waiting on the customer's go-ahead and what is
  scheduled. Site health lists the pages checked and each finding in plain words, and counts an image repeated on
  every page once.
- The plan holds at most five items, each with what, why and how it is measured. `mseo report add-plan` and
  `report add-note` add the operator's own items and notes after the customer text gate, and `report extras` lists
  or clears them.

### Conversion tracking repairs through approved batches
- A new batch item, `conversion_setting`, changes a conversion action through the Google Ads API: whether it is
  primary or secondary, whether it counts one conversion or every conversion per click, and its minimum call
  length. It is approved, applied, re-read and undone like every other batch item.
- When the tracking gate fails on double counting that mseo can repair, `mseo actions propose` and the weekly run
  write a repair batch: GA4 imports and Smart campaign call taps that double count become secondary, and call actions
  count one lead per click from calls of at least 60 seconds. For any other gate failure they still write no batch,
  and other Ads changes wait until the gate passes.
- API pulls add each conversion action's resource name and call length to the conversion_actions table.
- The customer report leaves out leads and cost per lead for a month in which Google Ads double counted, and prints
  conversions as whole numbers.

### Conversion-tracking gate
- `ads.tracking` can name actions that must stay secondary (`secondary_actions`) or removed (`removed_actions`).
  GA4 imports and lead forms listed in `primary_actions` are deliberate: they no longer fail
  `ga4_imports_secondary` or `one_primary_per_category`.
- Opt-in GA4 checks read the event-create rules and 28 days of event counts through the GA4 APIs. They fail on a
  rule that is missing or no longer matches (`ga4_rules`), two rules creating one event, or a rule on `page_path`,
  which the web tag never sends. A key event with no data in 28 days is a warning.
- Opt-in `site_markers` check that the pages the rules match on still carry the Google tags and the form.
- A GA4 read or page load that fails is `unchecked`, never `pass`. That covers an answer the reader cannot parse
  and a config with no GA4 account, so an opt-in read never stops the weekly job.
- A `site_markers` key is a path on the site. A key that names a scheme or another host fails the check and is
  never fetched.

### Correction send
- `mseo report approve --correction --reason TEXT` approves a corrected report for a month already sent. The customer
  gets "Corrected: " in the subject and a line naming the day of the send it replaces; the reason stays in the
  operator's records. The send record keeps every earlier delivered send, and `report status` shows the correction.

### Shipping a pull request
- `mseo ship PR` merges main into the PR's branch, waits for CI on that commit, merges it, installs the release,
  re-seals every workspace and runs doctor on each. If main moves while CI runs, the branch is updated and tested
  again. A run that stopped continues where it left off. `--dry-run` shows the steps.

### Watchdog
- The daily summary is written to `<state dir>/daily-summaries/<date>.txt`, one private file per day, and is no
  longer emailed. Failure alerts still email. A summary that cannot be written loses neither the watchdog's state
  nor the heartbeat.

### Operator time
- `mseo time log --workspace S --minutes N` records minutes spent on a customer, and `mseo time summary` totals them
  per customer per ISO week against the 120-minute weekly target. The entries are operator state, stored outside
  every workspace.

### Fixes
- The seal denies the operator's config folder and the LaunchAgents folder under both the real home and `$HOME`.
  It also denies the alerts config, the delivery config and the LaunchAgents folder wherever an environment
  variable moves them. A seal written before this change reports that it needs a re-seal.
- Setting one of those variables, or `HOME`, after sealing makes the seal stale until `mseo workspace seal` runs
  again with it set. A file moved by a variable is denied as a file.
- The monthly report and the customer report count a repeated Ads proposal once.
- The customer report no longer says work was done in a month with none on record. With no applied Ads change and
  no content published or sent, the "what we did" sentence is a fixed one from the program, whoever wrote the slot.
  The drafting prompt no longer offers "We kept your ads and your listing up to date" as a safe sentence. A report
  approved before this change still sends its approved text: run `mseo report approve` again for such a month.

## 1.2.0 (2026-12-04)

### Pulls by API only
- Search Console, GA4, Google Ads and Business Profile are pulled through Google's APIs. `mseo auth google`,
  `auth google-ads` and `auth google-business` run Google's consent once and store the credential in the Keychain.
  The Google Ads API takes no developer token: access is set on the Cloud project.
- A sealed workspace has no browser source. The seal and `doctor` refuse `api: false` and the `browser` and `export`
  adapters, and nothing falls back to Chrome. When an API is switched off or out of quota, the run-start check
  refuses the job with `precheck_failed` (Business Profile is skipped and the run goes on). If the API fails that
  way during a pull, the run stops with `api_unavailable`.
- Business Profile weekly figures (views, calls, directions, website clicks) are pulled.
- GA4 week and month totals come from a period-total query, not from summed days.

### A weekly job you can leave alone
- Every report uses only pulls from the job's own day. A re-run the same day pulls only the sources still missing.
- Each failed pull gets a failure class that decides the next step: stop the run, skip the sources of one Google
  account, skip one source, or record it only. `mseo runs show` and `runs summary` report the classes, and
  `runs summary` scores a trial against the success rule.
- Test mode (`run weekly --test`, with `--until DATE` to end a trial) keeps its data under `_test/`.
  `mseo run monthly` drafts the month once its weeks are in.
- Once `mseo release install` has run, scheduled jobs run the pinned release, not the checkout being edited.
- The watchdog names each failed source, its class and the step where it failed. It reports a missing heartbeat,
  drops alerts that no longer apply and rotates the launchd logs. `alerts.toml` can name the mail server (465 or
  587 with STARTTLS). An expired Claude login is caught early and named.
- A locked login Keychain at run start ends the job `refused` with `keychain_locked`, posts a macOS notification and
  exits 3. A weekly report email that did not send is `report_email_failed`: the job alerts and exits non-zero, and
  the week stays written.
- `mseo client validate` runs the seal's config rules, doctor and a Google Ads write probe for a customer.

### Schedule and wake
- Each workspace's slot is stored in the operator's state folder, so adding a customer never moves the others.
  API-only workspaces that ask for the same weekday and time start 5 minutes apart. `schedule status` lists every
  workspace's lane and slot.
- `schedule set` changes a workspace's schedule, the monthly window included. `wake show|set` wakes the Mac before
  the first job, a job holds the Mac awake while it runs, and doctor reports a missing wake.

### Google Ads changes by API
- `actions apply` sends an approved batch through the Google Ads API. It reads each target, checks it has not
  drifted, validates the operations with Google, applies them, writes one change record per applied operation and
  re-reads each target to confirm it. `actions undo` writes a one-item batch that reverses a change.

### Reports
- The weekly report has week-over-week changes, a headline, channel, campaign, query and page tables, and this
  week's actions. It is emailed with a styled HTML part. The monthly report compares the last 4 weeks with the 4
  before. AI visibility comes from OpenSEO's AI tracker.

### Monthly report delivery
- `report pull|draft|show|approve|send|status|evidence` take a calendar month from Google's APIs to an email the
  customer receives. Every figure in a sentence has to match a pulled number, the customer's text passes a gate for
  links, dates and wording, and the report is rendered as HTML and PDF.
- `report approve` asks at a terminal and binds the approval to the text, HTML and PDF hashes, the subject, From,
  Reply-To, the recipients and the seal. `report send --to-operator` sends a test copy to the operator, and
  `report send` sends the report to the customer.
- `mseo run monthly` pulls the month, drafts the sentences and records whether the report is waiting, ready or
  held. It never approves or sends. A held report, or a send that failed or ended unclear, makes it exit non-zero.

### Setup page
- `mseo setup page --open` writes a local page with each workspace's ten setup steps and whether each is done. You
  fill in the non-secret values on the page. Review and apply opens Terminal, lists every command with its old and
  new values and asks once. Passwords, Google consent and the Mac password are asked in Terminal, never on the page.
- A plan link is signed for this Mac's current page and runs once. `setup show` prints the same steps in Terminal,
  and `setup handler install` registers the one-click link handler.
- `secret set --prompt`, `alerts password --prompt` and `alerts heartbeat-url` read a secret with hidden input.

### Safety
- Publishing needs an operator approval record bound to the draft and the site. Approvals are stored where no agent
  can set the location.
- A scheduled run starts only one agent. That agent writes the monthly report's four sentences and has no tools
  and no MCP servers. A full seal runs that exact command and records the result as the agent posture, and
  `seal --approve` carries it forward.
- Seals can be signed. With `signing = "auto"` an API-only seal is signed once its agent posture has passed, and a
  signed workspace is never unsigned silently. `workspace signing` shows the mode, the decision and the key.
- The sealed settings deny mseo's own state folder. `seal --all` re-seals every workspace, and adding or removing a
  customer no longer blocks the others.
- `mseo release export` writes the public copy of the framework from one commit. It refuses to write while any file
  names a customer.

## 1.1.0 (2026-11-08)

### Guided onboarding
- `workspace init SLUG` walks every unfilled value of `customer.json` in file order, validates each answer against
  the schema rule for its path and asks again on a mismatch, asks for the WordPress application password with hidden
  input and stores it in the Keychain, offers the optional keys the runbook adds later, then runs doctor. Re-running
  asks only what is still missing. `--set PATH=VALUE` writes one field, `--answers FILE` fills the non-secret fields
  from JSON, `--no-prompt` reports what is missing with exit 3. The config is saved after every accepted answer, so
  Ctrl-D or Ctrl-C loses nothing. Exit 1 when doctor still reports a failed check, 3 when a value or credential is
  missing.
- Every command that stops on an unfilled placeholder now names that command.

## 1.0.0 (2026-11-08)

First production release. One framework for any customer. Each customer lives in its own sealed workspace.

### Workspaces and isolation
- `workspace new` creates a customer repo from a template. `customer.json` (schema customer/2) carries identity,
  accounts, schedule, content rules and industry vocabulary. Unfilled placeholders are listed in file order.
- `workspace seal` writes the workspace's Claude Code settings (deny rules and sandbox for every other workspace,
  transcripts, the Keychain and the operator's deny list), hashes `customer.json` and `facts.json`, and runs a live
  agent against the sandbox: seven rows that must be denied or must run, plus four for the pull settings. A skipped
  attempt is inconclusive and keeps the previous seal. A denied action that succeeds blocks every command.
- `doctor` checks config, credentials, identity clashes across workspaces, installed tools and the week's preflight.
- Credentials live in the macOS Keychain under `mseo.<slug>.<source>`, and `secret set` reads them from stdin.
- `lint customer-strings` fails on any identifying value from a real workspace, and `lint vocabulary` fails on industry
  terms from any workspace's config. Both run in the pre-commit hook and CI.

### Weekly data
- Browser pulls for Search Console, GA4 and Business Profile through a sealed Claude in Chrome agent, with the
  account attested from the tool's own output and the export tied to the attested account.
- Google Ads through the account's own report script writing ten tables a week to a Google Sheet, attested by the
  Sheet ID. `ads script install` prints the script to paste.
- Run records (mseo.run/2), week files (mseo.week/1) and outcomes (mseo.outcome/1), every derived file written
  through one symlink-refusing atomic writer.
- `run weekly` under launchd with a per-workspace lock, a machine-wide browser lock, a process-group kill and a
  coalition sweep. `schedule generate` writes the LaunchAgents, and `watchdog` alerts by email and pings a heartbeat.
- `week assemble` and `week report`, plus `shadow compare` as an optional check of a week file against the totals the
  report pages showed.

### Google Ads actions
- `ads tracking` gates everything on working conversion tracking. `ads audit` runs ten data-driven checks over the
  week's tables.
- `actions propose` writes numbered batches (mseo.batch/1). `actions approve` records an approval outside the
  workspaces root that signs the exact rows the script applies. `actions apply` writes the approved-changes file,
  and `actions status` reads the script's applied log. The sealed agent is denied approve and apply.
- `loop measure` compares four weeks before and after each applied item.

### Content
- Recipes (`templates/posts/recipes.json`): eight article shapes, ten variation axes, six Business Profile shapes.
  `content recipe` picks the next recipe most different from the last six posts, and `content new` fills a template.
- Pre-publish gates in `content check`: variation, E-E-A-T, claims against `facts.json`, links, wording, duplicates,
  humanizer receipt, research sidecar, schema. `publish` runs them again on the exact bytes and refuses any marker.
- Article, BreadcrumbList and FAQPage JSON-LD per post. a site-wide business schema snippet (`wp schema-deploy`).
- `content topics` shortlists next week's query gaps. `loop verify-live` checks a published piece.

### Site, visibility and reporting
- `site audit`: per-page and site-wide technical checks, Core Web Vitals through PageSpeed Insights, IndexNow
  submission (`site indexnow`, also after each publish).
- `ai-visibility prompts|run`: a monthly prompt set per customer and citation scoring of the answers.
- `report monthly`: the customer's month from the week files, with `TODO:` markers where a human sentence belongs.

### Quality evidence
- Security audits and pentests for each milestone under `docs/security/`, run on a model that did not write the code.
