"""`mseo auth google --workspace S [--client-file PATH] [--json] [--dry-run]`: the one-time Google API consent.

It reads a Desktop app OAuth client JSON (or the client already stored for it, for Business Profile or for Google
Ads: one Cloud project's Desktop client serves every scope), prints the consent URL, waits on
127.0.0.1 (an OS-chosen port) for Google's redirect, exchanges the code and stores {client_id, client_secret,
refresh_token} as the Keychain item mseo.<slug>.google_oauth. Search Console and GA4 pull by API with it when their
`accounts.<source>.adapter` is `api`. Exit 0 stored (or a dry run), 1 consent refused or incomplete, 3 could not run.

Every consent also asks for `openid email`. The email in Google's ID token (`consent_email`) and the granted scopes are
stored with the refresh token, and a consent by any account other than the expected one is refused (exit 1, nothing
stored). The expected email is `identity.email`, or the account's `identity_override.email`; every enabled source on a
shared credential (GA4 and Search Console) must expect the same one.

`mseo auth status --workspace S [--json]` lists each Google credential's Keychain item, consent email and scopes. It
reads the Keychain only: no network call.
"""

from __future__ import annotations

import sys

from mseo import google_api, secrets
from mseo.exits import EXIT_COULD_NOT_RUN, EXIT_FAIL, EXIT_OK

TRANSPORT = None  # tests set a fake; None is urllib
SERVER = None  # tests set a fake loopback server; None is a real one on 127.0.0.1


ADS_CREDENTIAL = "google_ads_api"
BUSINESS_CREDENTIAL = "google_business_api"
# The sources each Google credential serves; their expected emails must agree (design §4).
CREDENTIAL_SOURCES = {google_api.CREDENTIAL: ("ga4", "search_console"), ADS_CREDENTIAL: ("google_ads",),
                      BUSINESS_CREDENTIAL: ("business_profile",)}
IDENTITY_MISMATCH = "identity_mismatch"


class IdentityConflict(Exception):
    """The enabled sources on one shared credential expect different Google accounts."""


def _email_key(email: str) -> str | None:
    """The comparison key of an email: ASCII lower() after strip(), or None for an email that is not ASCII (a look-alike
    such as the Kelvin sign U+212A casefolds to an ASCII k, so non-ASCII is refused rather than folded)."""
    text = email.strip() if isinstance(email, str) else ""
    return text.lower() if text and text.isascii() else None


def same_email(got: str, want: str) -> bool:
    """True when `got` and `want` are the same ASCII email, ignoring case and surrounding spaces."""
    key = _email_key(got)
    return key is not None and key == _email_key(want)


def expected_email(ws, credential: str) -> tuple[str, str]:
    """(email, the customer.json field it comes from) the consent for `credential` must be given as: each enabled
    source's identity_override.email, else identity.email. IdentityConflict when the sources disagree. A source that
    does not pull by API (`api: false`, api_pull.uses_api) never signs in with the credential and does not count."""
    from mseo.adapters import api_pull

    wants: dict[str, tuple[str, str, str]] = {}  # comparison key -> (email, field, source)
    accounts = ws.config["accounts"]
    for source in CREDENTIAL_SOURCES[credential]:
        if source not in accounts or source not in ws.enabled_sources() or not api_pull.uses_api(ws, source):
            continue
        ident = ws.identity_for(source)
        field = f"accounts.{source}.identity_override.email" if ident["override"] else "identity.email"
        key = _email_key(ident["email"])
        wants.setdefault(key if key is not None else ident["email"].strip(), (ident["email"], field, source))
    if len(wants) > 1:
        named = " and ".join(f"{src} expects {email} ({field})" for email, field, src in wants.values())
        raise IdentityConflict(
            f"{named}, but they share one credential, {secrets.service_name(ws.slug, credential)}, and one consent. "
            "Make their identity_override emails agree (or remove the override) and run it again; nothing was stored")
    if wants:
        email, field, _ = next(iter(wants.values()))
        return email, field
    return ws.config["identity"]["email"], "identity.email"


def _mismatch(ws, credential: str, got: str, want: str, field: str) -> str:
    service = secrets.service_name(ws.slug, credential)
    sources = ", ".join(s for s in CREDENTIAL_SOURCES[credential] if s in ws.config["accounts"]) or "its sources"
    if _email_key(got) is None:
        return (f"refused: Google's consent was given as {got!r}, which has characters that are not ASCII; {service} "
                f"must be authorized as {want} ({field}). Sign in to Google as {want} and run it again. Nothing was "
                "stored")
    return (f"refused: Google's consent was given as {got}, but {service} must be authorized as {want} ({field}). "
            f"Sign in to Google as {want} and run it again; if {got} is meant to pull {sources}, set "
            f"accounts.<source>.identity_override.email to it first. Nothing was stored")


def _consent(ws, ctx, credential: str, client: dict, scopes: tuple, base: dict, want: str, field: str,
             prompt: str) -> dict | None:
    """Run the consent and check who gave it. The credential dict, or None after emitting the refusal."""
    try:
        print(f"{prompt} Sign in as {want}.", file=sys.stderr)
        cred = google_api.authorize(client, show_url=show_url, transport=TRANSPORT, server_factory=SERVER,
                                    scopes=scopes)
    except google_api.ApiError as exc:
        ctx.emit({"status": exc.status, **base, "error": str(exc), "messages": [f"{exc.status}: {exc}"]})
        return None
    got = cred["consent_email"]
    if not same_email(got, want):
        text = _mismatch(ws, credential, got, want, field)
        ctx.emit({"status": IDENTITY_MISMATCH, **base, "consent_email": got, "error": text, "messages": [text]})
        return None
    return cred


def _expected_or_refuse(ws, ctx, credential: str, base: dict) -> tuple[str, str] | None:
    try:
        return expected_email(ws, credential)
    except IdentityConflict as exc:
        ctx.emit({"status": IDENTITY_MISMATCH, **base, "error": str(exc), "messages": [f"refused: {exc}"]})
        return None


def show_url(url: str) -> None:
    """Print the consent URL on stderr (stdout stays the command's output, JSON with --json)."""
    print("Open this URL in Chrome, signed in as the Google account that can see this data:\n\n"
          f"{url}\n", file=sys.stderr, flush=True)


def _stored_client(ws, credentials: tuple[str, ...]) -> dict | None:
    """The OAuth client of the first of `credentials` stored with one. A Cloud project's Desktop client serves every
    scope, and the console no longer shows a client's secret again after it is created."""
    for source in credentials:
        if ws.keychain.exists(secrets.service_name(ws.slug, source), ws.slug):
            stored = ws.secret(source)
            if stored.get("client_id") and stored.get("client_secret"):
                return {"client_id": stored["client_id"], "client_secret": stored["client_secret"]}
    return None


def _client(args, ws) -> dict | None:
    """--client-file, else the client stored for Search Console and GA4, else the Business Profile or Google Ads one."""
    if args.client_file:
        return google_api.read_client_file(args.client_file)
    return _stored_client(ws, (google_api.CREDENTIAL, BUSINESS_CREDENTIAL, ADS_CREDENTIAL))


def cmd_auth_google(args, ctx) -> int:
    ws = ctx.open(args.workspace)
    service = secrets.service_name(ws.slug, google_api.CREDENTIAL)
    try:
        client = _client(args, ws)
    except (google_api.ApiError, secrets.CredentialError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_COULD_NOT_RUN
    if client is None:
        print(f"error: no stored Google OAuth client for {ws.slug}; pass --client-file with the Desktop app client "
              "JSON downloaded from Google Cloud", file=sys.stderr)
        return EXIT_COULD_NOT_RUN
    base = {"service": service, "client_id": client["client_id"], "scopes": list(google_api.SCOPES)}
    expected = _expected_or_refuse(ws, ctx, google_api.CREDENTIAL, base)
    if expected is None:
        return EXIT_FAIL
    want, field = expected
    base["expected_email"] = want
    if args.dry_run:
        ctx.emit({"status": "dry_run", **base, "messages": [
            f"would open Google's consent for {', '.join(s.rsplit('/', 1)[-1] for s in google_api.SCOPES)} as "
            f"{want}, listen on {google_api.LOOPBACK} for the answer and store {service}"]})
        return EXIT_OK
    cred = _consent(ws, ctx, google_api.CREDENTIAL, client, google_api.SCOPES, base, want, field,
                    "This consent is for Search Console and GA4: use the account that can see both.")
    if cred is None:
        return EXIT_FAIL
    secrets.validate_payload(ws, google_api.CREDENTIAL, cred)
    ws.keychain.set(service, ws.slug, cred, replace=True)
    ctx.emit({"status": "ok", **base, "consent_email": cred["consent_email"], "messages": [
        f"stored {service} (consent by {cred['consent_email']}); Search Console and GA4 with adapter api pull "
        "through it"]})
    return EXIT_OK


def cmd_auth_google_ads(args, ctx) -> int:
    """Consent for the adwords scope only; stores {client_id, client_secret, refresh_token, customer_id[,
    login_customer_id]} as mseo.<slug>.google_ads_api. No developer token: Google sunset them on 2026-09-09."""
    ws = ctx.open(args.workspace)
    service = secrets.service_name(ws.slug, ADS_CREDENTIAL)
    stored = ws.secret(ADS_CREDENTIAL) if ws.keychain.exists(service, ws.slug) else {}
    customer = args.customer_id or stored.get("customer_id")
    manager = args.login_customer_id or stored.get("login_customer_id")
    if not customer:
        print("error: no stored Google Ads credential to renew; pass --customer-id (and --client-file)",
              file=sys.stderr)
        return EXIT_COULD_NOT_RUN
    ids = {"customer_id": customer, **({"login_customer_id": manager} if manager else {})}
    try:
        client = (google_api.read_client_file(args.client_file) if args.client_file
                  else _stored_client(ws, (ADS_CREDENTIAL, google_api.CREDENTIAL, BUSINESS_CREDENTIAL)))
        if client is None:
            print(f"error: no stored Google OAuth client for {ws.slug}; pass --client-file with the Desktop app "
                  "client JSON downloaded from Google Cloud", file=sys.stderr)
            return EXIT_COULD_NOT_RUN
        # the ids are checked before anyone is sent to a consent page
        secrets.validate_payload(ws, ADS_CREDENTIAL, {**client, "refresh_token": "-", **ids})
    except (google_api.ApiError, secrets.CredentialError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_COULD_NOT_RUN
    base = {"service": service, "client_id": client["client_id"], "scopes": list(google_api.ADS_SCOPES)}
    expected = _expected_or_refuse(ws, ctx, ADS_CREDENTIAL, base)
    if expected is None:
        return EXIT_FAIL
    want, field = expected
    base["expected_email"] = want
    if args.dry_run:
        ctx.emit({"status": "dry_run", **base, "messages": [
            f"would open Google's consent for adwords as {want} and store {service}"]})
        return EXIT_OK
    cred = _consent(ws, ctx, ADS_CREDENTIAL, client, google_api.ADS_SCOPES, base, want, field,
                    "This consent is for Google Ads: use the account that can see the Ads account.")
    if cred is None:
        return EXIT_FAIL
    payload = secrets.validate_payload(ws, ADS_CREDENTIAL, {**cred, **ids})
    ws.keychain.set(service, ws.slug, payload, replace=True)
    ctx.emit({"status": "ok", **base, "customer_id": payload["customer_id"], "consent_email": cred["consent_email"],
              "messages": [f"stored {service} (consent by {cred['consent_email']})"]})
    return EXIT_OK


def _business_client(args, ws) -> dict | None:
    """The OAuth client: --client-file, else the one already stored for Business Profile, else the Google Ads one."""
    if args.client_file:
        return google_api.read_client_file(args.client_file)
    return _stored_client(ws, (BUSINESS_CREDENTIAL, ADS_CREDENTIAL))


def cmd_auth_google_business(args, ctx) -> int:
    """Consent for the business.manage scope only; stores {client_id, client_secret, refresh_token} as
    mseo.<slug>.google_business_api. Business Profile pulls by API with it when accounts.business_profile.adapter is
    api (Google must also have granted the Cloud project Business Profile API access)."""
    ws = ctx.open(args.workspace)
    service = secrets.service_name(ws.slug, BUSINESS_CREDENTIAL)
    try:
        client = _business_client(args, ws)
    except (google_api.ApiError, secrets.CredentialError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_COULD_NOT_RUN
    if client is None:
        print(f"error: no stored Google OAuth client for {ws.slug}; pass --client-file with the Desktop app client "
              "JSON downloaded from Google Cloud", file=sys.stderr)
        return EXIT_COULD_NOT_RUN
    base = {"service": service, "client_id": client["client_id"], "scopes": list(google_api.BUSINESS_SCOPES)}
    expected = _expected_or_refuse(ws, ctx, BUSINESS_CREDENTIAL, base)
    if expected is None:
        return EXIT_FAIL
    want, field = expected
    base["expected_email"] = want
    if args.dry_run:
        ctx.emit({"status": "dry_run", **base, "messages": [
            f"would open Google's consent for business.manage as {want} and store {service}"]})
        return EXIT_OK
    cred = _consent(ws, ctx, BUSINESS_CREDENTIAL, client, google_api.BUSINESS_SCOPES, base, want, field,
                    "This consent is for Google Business Profile: use the account that manages the profile.")
    if cred is None:
        return EXIT_FAIL
    payload = secrets.validate_payload(ws, BUSINESS_CREDENTIAL, cred)
    ws.keychain.set(service, ws.slug, payload, replace=True)
    ctx.emit({"status": "ok", **base, "consent_email": cred["consent_email"], "messages": [
        f"stored {service} (consent by {cred['consent_email']}); Business Profile with adapter api pulls through it"]})
    return EXIT_OK


def credential_status(ws) -> list[dict]:
    """Each Google credential's Keychain item, consent email (None: not recorded) and stored scopes. Keychain reads
    only; the refresh token and client secret are never part of the answer."""
    out = []
    for credential, sources in CREDENTIAL_SOURCES.items():
        service = secrets.service_name(ws.slug, credential)
        row = {"credential": credential, "service": service, "stored": False,
               "sources": [s for s in sources if s in ws.config["accounts"]], "consent_email": None, "scopes": []}
        if ws.keychain.exists(service, ws.slug):
            stored = ws.secret(credential)
            email, scopes = stored.get("consent_email"), stored.get("scopes")
            row.update(stored=True, consent_email=email if isinstance(email, str) and email else None,
                       scopes=scopes.split() if isinstance(scopes, str) else [])
        out.append(row)
    return out


def _status_line(row: dict) -> str:
    used = f" ({', '.join(row['sources'])})" if row["sources"] else ""
    if not row["stored"]:
        return f"{row['service']}{used}: not stored"
    email = row["consent_email"] or "consent email not recorded (re-run mseo auth to record it)"
    scopes = " ".join(row["scopes"]) or "not recorded"
    return f"{row['service']}{used}: {email}; scopes: {scopes}"


def cmd_auth_status(args, ctx) -> int:
    ws = ctx.open(args.workspace)
    rows = credential_status(ws)
    ctx.emit({"status": "ok", "workspace": ws.slug, "credentials": rows, "messages": [_status_line(r) for r in rows]})
    return EXIT_OK


def register(sub, parents) -> None:
    p = sub.add_parser("auth", help="Authorize Google API access for a workspace")
    asub = p.add_subparsers(dest="auth_command", required=True, parser_class=type(p))
    g = asub.add_parser("google", parents=[parents.workspace, parents.json, parents.dry_run],
                        help="Run Google's consent once and store the refresh token in the Keychain")
    g.add_argument("--client-file", help="The Desktop app OAuth client JSON from Google Cloud (first run)")
    g.set_defaults(func=cmd_auth_google, command_id="auth google")
    a = asub.add_parser("google-ads", parents=[parents.workspace, parents.json, parents.dry_run],
                        help="Run Google's consent for the Google Ads API and store the credential in the Keychain")
    a.add_argument("--client-file", help="The Desktop app OAuth client JSON from Google Cloud (default: the client "
                                         "already stored for Google Ads, Search Console and GA4, or Business Profile)")
    a.add_argument("--customer-id", help="The Google Ads account id (10 digits, hyphens allowed; default: the one "
                                         "already stored)")
    a.add_argument("--login-customer-id", help="The manager (MCC) account id, when the account is reached through one")
    a.set_defaults(func=cmd_auth_google_ads, command_id="auth google-ads")
    b = asub.add_parser("google-business", parents=[parents.workspace, parents.json, parents.dry_run],
                        help="Run Google's consent for the Business Profile APIs and store the credential in the Keychain")
    b.add_argument("--client-file", help="The Desktop app OAuth client JSON (default: the client already stored for "
                                         "Business Profile or Google Ads)")
    b.set_defaults(func=cmd_auth_google_business, command_id="auth google-business")
    st = asub.add_parser("status", parents=[parents.workspace, parents.json],
                         help="List each Google credential's Keychain item, consent email and scopes (no network)")
    st.set_defaults(func=cmd_auth_status, command_id="auth status")
