"""Test doubles. A fake keychain is passed in as a constructor argument; no environment variable switches it on."""

from __future__ import annotations

import json

from mseo.secrets import MissingCredential, SecretExists


class FakeKeychain:
    """Same interface as mseo.secrets.Keychain, held in memory. `calls` records every (op, service, account)."""

    def __init__(self, items: dict | None = None):
        self.items: dict[tuple[str, str], str] = {k: json.dumps(v) for k, v in (items or {}).items()}
        self.calls: list[tuple[str, str, str]] = []

    def exists(self, service: str, account: str) -> bool:
        self.calls.append(("exists", service, account))
        return (service, account) in self.items

    def probe_read(self, service: str, account: str) -> None:
        """An unlocked Keychain: the read succeeds (or finds no item) and nothing comes back."""
        self.calls.append(("probe_read", service, account))

    def get(self, service: str, account: str) -> dict:
        self.calls.append(("get", service, account))
        if (service, account) not in self.items:
            raise MissingCredential(f"no Keychain item {service} (account {account})")
        return json.loads(self.items[(service, account)])

    def set(self, service: str, account: str, payload: dict, replace: bool = False) -> None:
        self.calls.append(("set", service, account))
        if (service, account) in self.items and not replace:
            raise SecretExists(f"Keychain item {service} exists")
        self.items[(service, account)] = json.dumps(payload)

    def delete(self, service: str, account: str) -> bool:
        self.calls.append(("delete", service, account))
        return self.items.pop((service, account), None) is not None


class FakeWordPress:
    """Stands in for mseo.cms.wordpress.request / public_status / fetch_published. Records every call's site, so a
    test can prove which site a command talked to. Posts live in memory, keyed by slug."""

    def __init__(self, link_base: str):
        self.link_base = link_base.rstrip("/")
        self.sites: list[str] = []
        self.calls: list[tuple[str, str]] = []
        self.posts: dict[str, dict] = {}
        self.pages: dict[str, dict] = {}
        self.snippets: dict[int, dict] = {}
        self.snippet_mangle = False  # set to make the site store different code than it was sent
        self.next_id = 42
        self.fail_with = None  # set to a WPError to make every request raise it

    def install(self, monkeypatch, wordpress_module) -> "FakeWordPress":
        monkeypatch.setattr(wordpress_module, "request", self.request)
        monkeypatch.setattr(wordpress_module, "public_status", lambda url: 200)
        monkeypatch.setattr(wordpress_module, "fetch_published", self.fetch_published)
        return self

    def request(self, site, user, pw, method, path, payload=None, query=None):
        self.sites.append(site)
        self.calls.append((method, path))
        if self.fail_with:
            raise self.fail_with
        if path == "wp/v2/users/me":
            return 200, {"id": 1, "name": user, "roles": ["editor"], "capabilities": {"edit_posts": True}}
        if method == "GET" and path in ("wp/v2/posts", "wp/v2/pages", "wp/v2/elementor_snippet"):
            slug = (query or {}).get("slug")
            return 200, [p for p in self.posts.values() if p["slug"] == slug] if slug else []
        if method == "POST" and path.startswith("wp/v2/posts"):
            post_id = int(path.rsplit("/", 1)[1]) if path.count("/") == 3 else self.next_id
            self.next_id += post_id == self.next_id
            self.posts[payload["slug"]] = {"id": post_id, "slug": payload["slug"], "status": payload["status"],
                                           "content": {"raw": payload["content"]},
                                           "link": f"{self.link_base}/{payload['slug']}/"}
            return 201, self.posts[payload["slug"]]
        if method == "GET" and path.startswith("wp/v2/posts/"):
            post_id = int(path.rsplit("/", 1)[1])
            return 200, next(p for p in self.posts.values() if p["id"] == post_id)
        if method == "POST" and path.startswith("wp/v2/pages"):
            page_id = int(path.rsplit("/", 1)[1]) if path.count("/") == 3 else 7
            self.pages[payload["slug"]] = {"id": page_id, "slug": payload["slug"], "status": payload["status"],
                                           "content": {"raw": payload["content"]}, "link": f"{self.link_base}/{payload['slug']}/"}
            return 201, self.pages[payload["slug"]]
        if method == "GET" and path.startswith("wp/v2/pages/"):
            page_id = int(path.rsplit("/", 1)[1])
            return 200, next(p for p in self.pages.values() if p["id"] == page_id)
        if method == "POST" and path.startswith("wp/v2/elementor_snippet"):
            sid = int(path.rsplit("/", 1)[1]) if path.count("/") == 3 else 9
            self.snippets[sid] = {"id": sid, "status": payload["status"], "title": {"raw": payload["title"]},
                                  "meta": dict(payload["meta"]), "link": f"{self.link_base}/?p={sid}"}
            if self.snippet_mangle:
                self.snippets[sid]["meta"]["_elementor_code"] = "/* stripped by a filter */"
            return 201, self.snippets[sid]
        if method == "GET" and path.startswith("wp/v2/elementor_snippet/"):
            return 200, self.snippets[int(path.rsplit("/", 1)[1])]
        return 201, {"id": 7, "link": f"{self.link_base}/x/"}

    def fetch_published(self, site):
        self.sites.append(site)
        return [{"id": 1, "slug": "a-post", "date": "2026-11-01T09:00:00", "status": "publish",
                 "title": {"rendered": "A &amp; post"}, "content": {"rendered": "<p>Body&nbsp;text</p>"},
                 "link": f"{site}/a-post/"}]


class FakeGoogleApi:
    """Google's token endpoint and the calls each adapter's prove() makes (Search Console sites, the Google Ads
    customer row, GA4's one-row runReport, the Business Profile location), for one workspace's configured accounts. `override` maps a URL
    prefix to a fixed (status, body); `refused` names URL prefixes that fail as a network error. `calls` records
    (method, url) in order."""

    def __init__(self, config: dict, *, override: dict | None = None, refused=(), ads_seen: str | None = None):
        accounts = config["accounts"]
        self.site = (accounts.get("search_console") or {}).get("id")
        self.ads = "".join(ch for ch in str((accounts.get("google_ads") or {}).get("id", "")) if ch.isdigit())
        self.ads_seen = ads_seen or self.ads
        self.location = (accounts.get("business_profile") or {}).get("id")
        self.property = (accounts.get("ga4") or {}).get("id")
        self.override, self.refused = override or {}, tuple(refused)
        self.calls: list[tuple[str, str]] = []

    def __call__(self, method, url, headers, body, timeout):
        from mseo import google_api
        from mseo.adapters import business_profile_api, ga4_api, google_ads_api, search_console_api

        self.calls.append((method, url))
        if url.startswith(self.refused):
            raise OSError("connection refused (fake)")
        for prefix, (status, answer) in self.override.items():
            if url.startswith(prefix):
                return status, json.dumps(answer).encode()
        if url == google_api.TOKEN_URI:
            return 200, json.dumps({"access_token": "at", "expires_in": 3600}).encode()
        if url == f"{search_console_api.BASE}/sites":
            return 200, json.dumps({"siteEntry": [{"siteUrl": self.site, "permissionLevel": "siteOwner"}]}).encode()
        if url == f"{google_ads_api.BASE}/customers/{self.ads}/googleAds:search":
            return 200, json.dumps({"results": [{"customer": {"id": self.ads_seen,
                                                              "descriptiveName": "Fixture"}}]}).encode()
        if url == f"{ga4_api.BASE}/properties/{self.property}:runReport" and json.loads(body) == ga4_api.PROOF_BODY:
            return 200, json.dumps({"metricHeaders": [{"name": "sessions", "type": "TYPE_INTEGER"}],
                                    "rows": [{"metricValues": [{"value": "3"}]}], "rowCount": 1}).encode()
        if url.startswith(f"{business_profile_api.INFO_BASE}/locations/{self.location}"):
            return 200, json.dumps({"name": f"locations/{self.location}", "title": "Fixture"}).encode()
        raise AssertionError(f"unexpected {method} {url}")
