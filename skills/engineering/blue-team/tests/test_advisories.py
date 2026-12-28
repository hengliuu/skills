"""Offline tests for advisories.py: every request goes through the fetch seam and is faked.

Run: python3 -m unittest discover -s tests   (from the skill folder)
"""

from __future__ import annotations

import datetime
import http.client
import http.server
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import advisories as adv  # noqa: E402

OSV = "https://api.osv.dev/v1"
GH = "https://api.github.com/repos/"
KEV = "https://www.cisa.gov/sites/default/files/feeds/known_exploited_vulnerabilities.json"
GHSA = "GHSA-aaaa-bbbb-cccc"


def osv_vuln(vid, aliases=(), sev="HIGH", name="github.com/acme/widget/v2", eco="Go",
             fixed="2.3.1", **extra):
    events = [{"introduced": "0"}] + ([{"fixed": fixed}] if fixed else [])
    d = {
        "id": vid, "aliases": list(aliases), "summary": "osv title",
        "published": "2024-05-01T00:00:00Z",
        "database_specific": {"severity": sev} if sev else {},
        "affected": [{"package": {"name": name, "ecosystem": eco},
                      "ranges": [{"type": "SEMVER", "events": events}]}],
    }
    d.update(extra)
    return d


def gh_adv(ghsa=GHSA, cve="CVE-2024-0001", sev="high", name="github.com/acme/widget/v2",
           eco="go", rng="< 2.3.1", patched="2.3.1", **extra):
    d = {
        "ghsa_id": ghsa, "cve_id": cve, "summary": "maintainer title", "severity": sev,
        "state": "published", "published_at": "2024-04-30T00:00:00Z", "withdrawn_at": None,
        "identifiers": [{"type": "GHSA", "value": ghsa}] + ([{"type": "CVE", "value": cve}] if cve else []),
        "vulnerabilities": [{"package": {"ecosystem": eco, "name": name},
                             "vulnerable_version_range": rng, "patched_versions": patched}],
    }
    d.update(extra)
    return d


class World:
    """A fake network. Unknown URLs fail the test, a failed source is `down`."""

    def __init__(self):
        self.osv, self.vulns, self.gh, self.kev, self.down, self.calls = {}, {}, {}, [], [], []
        self.extra = {}
        self.env, self.goenv = {}, {}

    def __call__(self, url, body=None):
        self.calls.append((url, body))
        for part in self.down:
            if part in url:
                raise adv.FetchError(url + ": HTTP 500")
        if url == OSV + "/querybatch":
            res = [{"vulns": [{"id": i} for i in self.osv.get(q["package"]["name"], [])]}
                   for q in body["queries"]]
            return 200, {"results": res}, ""
        if url.startswith(OSV + "/vulns/"):
            got = self.vulns.get(url.rsplit("/", 1)[1])
            return (200, got, "") if got else (404, None, "")
        if url.startswith(GH):
            repo = "/".join(url[len(GH):].split("/")[:2])
            got = self.gh.get(repo, [])
            return (404, None, "") if got == 404 else (200, got, "")
        if url == KEV:
            return 200, {"vulnerabilities": [{"cveID": c} for c in self.kev]}, ""
        if url in self.extra:
            return 200, self.extra[url], ""
        if re.search(r"/@latest$|/latest$|pypi\.org/pypi/[^/]+/json$", url):
            return 404, None, ""
        raise AssertionError("unexpected request " + url)


def git(d, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com",
                    "-c", "commit.gpgsign=false", "-C", str(d), *args],
                   check=True, capture_output=True)


def make_repo(tmp, files, name="repo"):
    d = Path(tmp) / name
    d.mkdir()
    git(d, "init", "-q")
    for rel, text in files.items():
        (d / rel).parent.mkdir(parents=True, exist_ok=True)
        (d / rel).write_text(text)
    git(d, "add", ".")
    git(d, "commit", "-q", "-m", "x")
    return d


GOMOD = "module example.org/app\n\ngo 1.22\n\nrequire github.com/acme/widget/v2 v2.3.0\n"


def run(world, d, *flags):
    out = io.StringIO()
    dirs = d if isinstance(d, (list, tuple)) else [d]
    env = {k: v for k, v in os.environ.items() if k not in ("GOPRIVATE", "GONOPROXY")}
    env["HOME"] = os.path.join(os.sep, "nonexistent-home")  # never the real ~/.npmrc
    env.update(world.env)
    with mock.patch.object(adv, "fetch", world), mock.patch.dict(os.environ, env, clear=True), \
            mock.patch.object(adv, "go_env", lambda names: world.goenv):
        code = adv.main(list(flags) + [str(x) for x in dirs], out=out)
    text = out.getvalue()
    return code, (json.loads(text) if "--json" in flags else text)


class Base(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.tmp = t.name
        self.world = World()

    def repo(self, files=None):
        return make_repo(self.tmp, files or {"go.mod": GOMOD})


class ParserTests(unittest.TestCase):
    def test_gomod_require_indirect_and_replace(self):
        text = """module example.org/app

require github.com/a/one v1.0.0
require (
\tgithub.com/b/two v2.0.0 // indirect
\tgithub.com/c/three v3.0.0
\tgithub.com/d/four v4.0.0
\tgithub.com/e/five v5.0.0
)
replace github.com/b/two => github.com/fork/two v2.0.1
replace (
\tgithub.com/c/three v3.0.0 => github.com/fork/three v3.0.9
\tgithub.com/c/three v9.9.9 => github.com/fork/other v1.0.0
\tgithub.com/d/four => ../local
)
"""
        got = {(n, v): d for n, v, d in adv.parse_gomod(text)}
        self.assertEqual(got, {
            ("github.com/a/one", "v1.0.0"): True,
            ("github.com/fork/two", "v2.0.1"): False,
            ("github.com/fork/three", "v3.0.9"): True,
            ("github.com/e/five", "v5.0.0"): True,
        })  # the local-path replacement drops four, the v9.9.9 replace is not ours

    PNPM = """lockfileVersion: '9.0'

settings:
  autoInstallPeers: true

importers:

  .:
    dependencies:
      next:
        specifier: ^16.4.6
        version: 16.4.6(react@19.0.0)
      '@scope/pkg':
        specifier: 1.0.0
        version: 1.0.0
    devDependencies:
      local:
        specifier: workspace:*
        version: link:../local

packages:

  '@scope/pkg@1.0.0':
    resolution: {integrity: sha512-x}

  next@16.4.6:
    resolution: {integrity: sha512-y}

  semver@7.5.0:
    resolution: {integrity: sha512-z}

snapshots:

  next@16.4.6(react@19.0.0):
    dependencies:
      semver: 7.5.0
"""

    def test_pnpm_v9(self):
        got = {(n, v): d for n, v, d in adv.parse_pnpm(self.PNPM)}
        self.assertEqual(got, {("@scope/pkg", "1.0.0"): True, ("next", "16.4.6"): True,
                               ("semver", "7.5.0"): False})

    def test_pnpm_unknown_version_fails_loudly(self):
        for head in ("lockfileVersion: '6.0'", "lockfileVersion: '10.0'", "settings:"):
            with self.assertRaises(adv.ParseError):
                adv.parse_pnpm(head + "\npackages:\n")

    def npmlock(self, version):
        return json.dumps({"lockfileVersion": version, "packages": {
            "": {"name": "app", "dependencies": {"left": "^1.0.0"}, "devDependencies": {"@s/dev": "1"}},
            "node_modules/left": {"version": "1.2.0"},
            "node_modules/left/node_modules/deep": {"version": "0.1.0"},
            "node_modules/@s/dev": {"version": "1.0.0"},
            "node_modules/linked": {"link": True, "resolved": "../x"},
        }})

    def test_npm_lock_v2_and_v3(self):
        for v in (2, 3):
            got = {(n, ver): d for n, ver, d in adv.parse_npmlock(self.npmlock(v))}
            self.assertEqual(got, {("left", "1.2.0"): True, ("deep", "0.1.0"): False,
                                   ("@s/dev", "1.0.0"): True})

    def test_npm_lock_v1_fails_loudly(self):
        with self.assertRaises(adv.ParseError):
            adv.parse_npmlock(json.dumps({"lockfileVersion": 1, "dependencies": {}}))

    def test_uv_lock(self):
        text = """version = 1
requires-python = ">=3.9"

[[package]]
name = "requests"
version = "2.31.0"
source = { registry = "https://pypi.org/simple" }
dependencies = [
    { name = "urllib3" },
]

[[package]]
name = "urllib3"
version = "2.0.7"
source = { registry = "https://pypi.org/simple" }

[[package]]
name = "My_App"
version = "0.1.0"
source = { virtual = "." }
dependencies = [
    { name = "requests" },
]

[package.dev-dependencies]
dev = [
    { name = "pytest" },
]

[[package]]
name = "pytest"
version = "8.0.0"
source = { registry = "https://pypi.org/simple" }
"""
        got = {(n, v): d for n, v, d in adv.parse_uv(text)}
        self.assertEqual(got, {("requests", "2.31.0"): True, ("urllib3", "2.0.7"): False,
                               ("pytest", "8.0.0"): True})


class RangeTests(unittest.TestCase):
    def test_forms(self):
        cases = [
            (">= 16.0.0, <= 16.5.1", "16.5.1", True), (">= 16.0.0, <= 16.5.1", "16.5.2", False),
            (">= 16.0.0, <= 16.5.1", "15.9.9", False),
            ("< 5.14.1", "5.14.0", True), ("< 5.14.1", "5.14.1", False),
            ("<= v1.6.0", "v1.6.0", True), ("<= v1.6.0", "1.6.1", False),
            ("= 0.6.4", "0.6.4", True), ("= 0.6.4", "0.6.5", False),
            ("<=1.2.3", "1.2.3", True), ("<=1.2.3", "1.2.4", False),
            ("all versions", "9.9.9", True), ("*", "0.0.1", True),
            ("1.x", "1.9.0", True), ("1.x", "2.0.0", False), ("1.2.x", "1.3.0", False),
            ("v1.0 - v1.2", "1.1.5", True), ("v1.0 - v1.2", "1.3.0", False),
            ("1.2.3", "1.2.3", True), ("1.2.3", "1.2.4", False),
            ("< 1.0.0 || >= 2.0.0, < 2.1.0", "2.0.5", True),
            ("< 1.0.0 || >= 2.0.0, < 2.1.0", "1.5.0", False),
            (">= 16.0.0 < 16.3.6", "16.3.5", True), (">= 16.0.0 < 16.3.6", "16.3.6", False),
            (">=13.0.0 <= 15.5.27; > 16.0.0 <= 16.4.0", "16.2.0", True),
            (">=13.0.0 <= 15.5.27; > 16.0.0 <= 16.4.0", "16.4.6", False),
            (">15.0.4 and <15.2.0", "15.1.0", True), ("=> 11.1.4 < 12.3.5", "12.0.0", True),
            ("10.0.0 <= 12.0.10", "11.0.0", True), ("10.0.0 <= 12.0.10", "13.0.0", False),
            ("< 14.2.31, 15.0.0 - 15.4.4", "15.1.0", True), ("< 14.2.31, 15.0.0 - 15.4.4", "14.9.0", False),
            ("< 2.0.0-rc.1", "2.0.0-beta.2", True), ("< 2.0.0-rc.1", "2.0.0", False),
        ]
        for text, ver, want in cases:
            with self.subTest(text=text, ver=ver):
                self.assertIs(adv.affected(text, ver, "npm"), want)

    def test_unparseable_is_none(self):
        for text in ("", None, "versions before the fix", ">= banana", "~> 1.2", "<"):
            with self.subTest(text=text):
                self.assertIsNone(adv.affected(text, "1.0.0", "npm"))

    def test_prerelease_order_semver(self):
        order = ["1.0.0-alpha", "1.0.0-alpha.1", "1.0.0-alpha.beta", "1.0.0-beta", "1.0.0-beta.2",
                 "1.0.0-beta.11", "1.0.0-rc.1", "1.0.0", "1.0.1", "1.10.0", "2.0.0"]
        keys = [adv.vkey(v, "npm") for v in order]
        self.assertEqual(keys, sorted(keys))
        self.assertEqual(adv.vkey("v1.0", "Go"), adv.vkey("1.0.0+build", "Go"))

    def test_pep440(self):
        order = ["1.0.dev1", "1.0a1", "1.0b2", "1.0rc1", "1.0", "1.0.post1", "1.1"]
        keys = [adv.vkey(v, "PyPI") for v in order]
        self.assertEqual(keys, sorted(keys))
        self.assertEqual(adv.vkey("1.0", "PyPI"), adv.vkey("1.0.0", "PyPI"))
        self.assertIs(adv.affected("< 1.0rc1", "1.0b2", "PyPI"), True)

    def test_go_major_suffix(self):
        same = adv.same_pkg
        self.assertTrue(same("Go", "github.com/a/b/v5", "github.com/a/b/v5"))
        self.assertTrue(same("Go", "github.com/a/b/v5", "https://github.com/a/b"))
        self.assertTrue(same("Go", "github.com/a/b", "github.com/a/b"))
        self.assertFalse(same("Go", "github.com/a/b/v5", "github.com/a/b/v4"))
        self.assertFalse(same("Go", "github.com/a/b", "github.com/a/b/v2"))
        self.assertFalse(same("Go", "github.com/a/b", "github.com/a/other"))
        self.assertTrue(same("PyPI", "my-pkg", "My_Pkg"))


class NewRangeTests(unittest.TestCase):
    def test_through_and_wildcards(self):
        cases = [
            ("1.0.0 through 1.2.0", "1.1.0", True), ("v1.0 THROUGH v1.2", "1.3.0", False),
            ("< 16.3.?", "16.3.9", True), ("< 16.3.?", "16.4.0", False), ("< 16.3.?", "16.2.0", True),
            ("<= 16.3.?", "16.3.9", True), ("<= 16.3.?", "16.4.0", False),
            (">= 16.3.?", "16.3.0", True), (">= 16.3.?", "16.2.9", False),
            ("> 16.3.?", "16.3.0", True),
            (">= 16.0.0 < 16.3.?", "16.3.8", True), (">= 16.0.0 < 16.3.?", "16.4.6", False),
            ("16.3.?", "16.3.4", True), ("16.3.?", "16.4.0", False), ("< 2.x", "1.9.0", True),
        ]
        for text, ver, want in cases:
            with self.subTest(text=text, ver=ver):
                self.assertIs(adv.affected(text, ver, "npm"), want)

    def test_wildcard_patch(self):
        pick = lambda text, v: adv.pick_fixed(text, v, "npm")  # noqa: E731
        self.assertEqual(pick("16.3.?", "16.4.6"), (None, "already"))  # an older minor of our major
        self.assertEqual(pick("16.3.?", "16.3.2"), (None, "unreadable"))  # our own minor: unknown
        self.assertEqual(pick("16.3.?, 15.5.?", "16.4.6"), (None, "already"))


class PrivateTests(Base):
    def test_go_prefix_matching_rule(self):
        pats = ["corp.example", "github.com/acme/*", "@acme/*", "Foo*/bar"]
        yes = [("Go", "corp.example/x/y"), ("Go", "corp.example"), ("Go", "github.com/acme/x/v2"),
               ("npm", "@acme/tool"), ("npm", "@ACME/tool"), ("Go", "Foo1/bar/baz")]
        no = [("Go", "corp.example.org/x"), ("Go", "github.com/acme"), ("Go", "github.com/acmeco/x"),
              ("npm", "@acmeco/tool"), ("npm", "acme"), ("Go", "other/corp.example")]
        for eco, name in yes:
            self.assertTrue(adv.is_private(eco, name, pats), name)
        for eco, name in no:
            self.assertFalse(adv.is_private(eco, name, pats), name)
        self.assertFalse(adv.is_private("Go", "x/y", [""]))

    def test_npm_private_by_nature(self):
        pk = {"": {"dependencies": {"left": "1"}},
              "node_modules/left": {"version": "1.0.0", "resolved": "https://registry.npmjs.org/left/-/left-1.0.0.tgz"},
              "node_modules/gitdep": {"version": "1.0.0", "resolved": "git+ssh://git@git.example/x/y.git#abc"},
              "node_modules/filedep": {"version": "1.0.0", "resolved": "file:../x"},
              "node_modules/mirror": {"version": "1.0.0", "resolved": "https://npm.corp.example/mirror/-/m.tgz"},
              "node_modules/linked": {"link": True, "resolved": "ws"},
              "ws": {"version": "0.0.1"},
              "node_modules/bundled": {"version": "2.0.0", "inBundle": True}}
        priv = []
        got = adv.parse_npmlock(json.dumps({"lockfileVersion": 3, "packages": pk}), priv)
        self.assertEqual(sorted(n for n, _, _ in got), ["bundled", "left"])
        self.assertEqual(sorted(n for n, _ in priv), ["filedep", "gitdep", "linked", "mirror", "ws"])

    def test_pnpm_private_by_nature(self):
        text = """lockfileVersion: '9.0'

packages:

  left@1.0.0:
    resolution: {integrity: sha512-x}

  tarball@1.0.0:
    resolution: {tarball: https://files.example/t.tgz}

  gitdep@1.0.0:
    resolution: {commit: abc, repo: git@git.example:x/y.git, type: git}
"""
        priv = []
        self.assertEqual([n for n, _, _ in adv.parse_pnpm(text, priv)], ["left"])
        self.assertEqual(sorted(n for n, _ in priv), ["gitdep", "tarball"])

    def test_uv_private_by_nature(self):
        text = ('version = 1\n\n[[package]]\nname = "pub"\nversion = "1.0"\n'
                'source = { registry = "https://pypi.org/simple" }\n\n'
                '[[package]]\nname = "gitpy"\nversion = "1.0"\nsource = { git = "https://git.example/x" }\n\n'
                '[[package]]\nname = "mirror"\nversion = "1.0"\nsource = { registry = "https://pypi.corp.example/simple" }\n')
        priv = []
        self.assertEqual([n for n, _, _ in adv.parse_uv(text, priv)], ["pub"])
        self.assertEqual(sorted(n for n, _ in priv), ["gitpy", "mirror"])

    def test_nothing_private_is_ever_sent(self):
        secret_go, secret_env, secret_scope = "corp.example/internal/secretlib", "github.com/hidden/tool", "@acme/vault"
        d = make_repo(self.tmp, {
            "go.mod": "module m\nrequire (\n\t%s v1.0.0\n\t%s v1.2.0\n\tgithub.com/acme/widget/v2 v2.3.0\n)\n"
                      % (secret_go, secret_env),
            "package-lock.json": json.dumps({"lockfileVersion": 3, "packages": {
                "": {"dependencies": {"@acme/vault": "1", "gitonly": "1", "left": "1"}},
                "node_modules/@acme/vault": {"version": "1.0.0", "resolved": "https://registry.npmjs.org/x.tgz"},
                "node_modules/gitonly": {"version": "1.0.0", "resolved": "git+https://git.example/gitonly.git#a"},
                "node_modules/left": {"version": "1.0.0", "resolved": "https://registry.npmjs.org/left.tgz"}}}),
        })
        w = self.world
        w.env = {"GOPRIVATE": "corp.example"}
        w.goenv = {"GONOPROXY": "github.com/hidden/*"}  # the environment wins, `go env` fills the gap
        w.extra = {"https://registry.npmjs.org/left/1.0.0": {"repository": "github:l/left"}}
        code, text = run(w, d, "--private", "@acme/*")
        seen = json.dumps(w.calls)
        for name in (secret_go, secret_env, secret_scope, "gitonly", "secretlib", "hidden", "vault"):
            self.assertNotIn(name, seen)
            self.assertNotIn(name.replace("/", "%2F"), seen)
            self.assertNotIn(name, text)
        self.assertIn("4 private packages not sent anywhere", text)
        self.assertTrue(any("left" in u for u, _ in w.calls))
        code, data = run(w, d, "--private", "@acme/*", "--json")
        self.assertEqual(data["checked"]["private"], 4)
        self.assertNotIn(secret_go, json.dumps(data))

    def test_go_env_used_when_variable_unset(self):
        d = self.repo({"go.mod": "module m\nrequire corp.example/lib v1.0.0\n"})
        self.world.goenv = {"GOPRIVATE": "corp.example", "GONOPROXY": ""}
        code, text = run(self.world, d)
        self.assertNotIn("corp.example", json.dumps(self.world.calls))
        self.assertIn("1 private packages not sent anywhere", text)

    def test_unreadable_go_env_stops_before_anything_is_sent(self):
        d = self.repo()

        def broken(names):
            raise adv.FetchError("go env failed")

        out = io.StringIO()
        with mock.patch.object(adv, "fetch", self.world), mock.patch.object(adv, "go_env", broken), \
                mock.patch.dict(os.environ, {}, clear=True):
            code = adv.main([str(d)], out=out)
        self.assertEqual((code, self.world.calls), (2, []))
        self.assertIn("go env failed", out.getvalue())


class GroupingTests(Base):
    def test_short_names(self):
        self.assertEqual(adv.short_names(["/w/a/api", "/w/a/worker"]), {"/w/a/api": "api", "/w/a/worker": "worker"})
        self.assertEqual(adv.short_names(["/w/a/api", "/w/b/api", "/w/b/web"]),
                         {"/w/a/api": "a/api", "/w/b/api": "b/api", "/w/b/web": "web"})
        self.assertEqual(adv.short_names(["/w/api"]), {"/w/api": "api"})

    def test_one_finding_one_line_with_places(self):
        a = make_repo(self.tmp, {"go.mod": GOMOD}, "api")
        b = make_repo(self.tmp, {"go.mod": GOMOD}, "worker")
        c = make_repo(self.tmp, {"go.mod": "module m\nrequire github.com/acme/widget/v2 v2.3.0 // indirect\n"}, "web")
        self.world.gh = {"acme/widget": [gh_adv()]}
        code, text = run(self.world, [a, b, c])
        self.assertEqual(text.count(GHSA), 1)
        self.assertIn("in: api, web, worker (go.mod)", text)
        code, data = run(self.world, [a, b, c], "--json")
        self.assertEqual(len(data["findings"]), 3)

    def test_check_by_hand_and_not_checked_grouped(self):
        a = make_repo(self.tmp, {"go.mod": GOMOD}, "api")
        b = make_repo(self.tmp, {"go.mod": GOMOD}, "worker")
        self.world.gh = {"acme/widget": [gh_adv(rng="the old releases")]}
        code, text = run(self.world, [a, b])
        self.assertEqual(text.count("the old releases"), 1)
        self.assertIn("in: api, worker (go.mod)", text)
        self.world.gh = {"acme/widget": 404}
        code, text = run(self.world, [a, b])
        self.assertEqual(text.count("404"), 1)


class SeverityTests(Base):
    def setUp(self):
        super().setUp()
        self.d = self.repo()
        self.world.osv = {"github.com/acme/widget/v2": ["GO-2024-9"]}

    def test_severity_taken_from_the_ghsa_alias(self):
        w = self.world
        w.vulns = {"GO-2024-9": osv_vuln("GO-2024-9", [GHSA], sev=None), GHSA: osv_vuln(GHSA, sev="HIGH")}
        code, data = run(w, self.d, "--json")
        self.assertEqual(data["findings"][0]["severity"], "high")
        self.assertEqual(code, 1)

    def test_unknown_severity_is_listed_after_the_high_ones_and_keeps_exit_code(self):
        w = self.world
        w.vulns = {"GO-2024-9": osv_vuln("GO-2024-9", [GHSA], sev=None)}  # alias has no record
        w.gh = {"acme/other": []}
        code, text = run(w, self.d)
        self.assertEqual(code, 0)
        self.assertIn("SEVERITY UNKNOWN", text)
        self.assertNotIn("lower severity", text)
        w.osv["github.com/acme/widget/v2"] = ["GO-2024-9", "GO-2024-8"]
        w.vulns["GO-2024-8"] = osv_vuln("GO-2024-8", ["CVE-2024-5"], sev="CRITICAL")
        code, text = run(w, self.d)
        self.assertLess(text.index("CRITICAL"), text.index("SEVERITY UNKNOWN"))

    def test_alias_lookup_failure_is_exit_2(self):
        w = self.world
        w.vulns = {"GO-2024-9": osv_vuln("GO-2024-9", [GHSA], sev=None)}
        w.down = [GHSA]
        self.assertEqual(run(w, self.d)[0], 2)


class ContradictionTests(Base):
    def test_range_and_patch_contradiction(self):
        d = self.repo()
        recent = (datetime.date.today() - datetime.timedelta(days=5)).isoformat() + "T00:00:00Z"
        old = (datetime.date.today() - datetime.timedelta(days=200)).isoformat() + "T00:00:00Z"
        self.world.gh = {"acme/widget": [gh_adv(rng=">= 1.0.0", patched="v2.1.0, v2.2.9", published_at=recent)]}
        code, data = run(self.world, d, "--json")
        self.assertEqual(data["findings"], [])
        h = data["check_by_hand"][0]
        self.assertIn(">= 1.0.0", h["range"])
        self.assertIn("v2.2.9", h["range"])
        self.world.gh = {"acme/widget": [gh_adv(rng=">= 1.0.0", patched="v2.1.0, v2.2.9", published_at=old)]}
        code, data = run(self.world, d, "--json")
        self.assertEqual((data["findings"], data["check_by_hand"]), ([], []))
        self.world.gh = {"acme/widget": [gh_adv(rng=">= 1.0.0", patched="v2.1.0, v2.2.9", published_at="garbage")]}
        self.assertEqual(len(run(self.world, d, "--json")[1]["check_by_hand"]), 1)


class MappingTests(Base):
    def test_pypi_ignores_github_non_repository_links(self):
        info = {"info": {"home_page": "https://github.com/sponsors/someone", "project_urls": {
            "Funding": "https://github.com/sponsors/someone", "Homepage": "https://github.com/orgs/acme/people",
            "Source": "https://github.com/py/lib"}}}
        self.world.extra = {"https://pypi.org/pypi/pylib/1.0/json": info}
        with mock.patch.object(adv, "fetch", self.world):
            self.assertEqual(adv.map_repo(("PyPI", "pylib", "1.0")), ("py/lib", None))
            info["info"]["project_urls"] = {"Funding": "https://github.com/sponsors/someone"}
            info["info"]["home_page"] = "https://github.com/apps/bot"
            self.assertEqual(adv.map_repo(("PyPI", "pylib", "1.0"))[0], None)

    def test_pypi_prefers_source_keys(self):
        self.world.extra = {"https://pypi.org/pypi/pylib/1.0/json": {"info": {"project_urls": {
            "Homepage": "https://github.com/py/homepage-site", "Repository": "https://github.com/py/lib"}}}}
        with mock.patch.object(adv, "fetch", self.world):
            self.assertEqual(adv.map_repo(("PyPI", "pylib", "1.0"))[0], "py/lib")


class PatchedTests(unittest.TestCase):
    def test_prefers_our_release_line(self):
        pick = lambda text, v: adv.pick_fixed(text, v, "npm")  # noqa: E731
        patches = "v16.0.7, 15.5.7, 15.1.9, 15.2.8, 16.1.0-canary.12"
        self.assertEqual(pick(patches, "16.4.6"), (None, "already"))  # a newer minor of a patched major
        self.assertEqual(pick(patches, "15.1.0"), ("15.1.9", "ok"))
        self.assertEqual(pick(patches, "15.1.10"), (None, "already"))
        self.assertEqual(pick(patches, "15.3.0"), ("15.5.7", "ok"))
        self.assertEqual(pick("16.5.2", "16.4.6"), ("16.5.2", "ok"))
        self.assertEqual(pick("14.2.10", "16.4.6"), (None, "other"))
        self.assertEqual(pick("16.3.?", "16.4.6"), (None, "already"))
        self.assertEqual(pick("", "1.0.0"), (None, "ok"))


class GitTests(Base):
    def test_ref_reads_committed_file_and_skips_vendor_dirs(self):
        d = self.repo({"go.mod": GOMOD, "node_modules/x/go.mod": "module x\nrequire a.b/c v1.0.0\n",
                       "vendor/y/go.mod": "module y\nrequire a.b/d v1.0.0\n"})
        (d / "go.mod").write_text(GOMOD.replace("v2.3.0", "v2.9.9"))
        self.world.osv = {}
        code, data = run(self.world, d, "--ref", "HEAD", "--json")
        queried = [q["package"]["name"] + " " + q["version"]
                   for u, b in self.world.calls if u.endswith("/querybatch") for q in b["queries"]]
        self.assertEqual(queried, ["github.com/acme/widget/v2 2.3.0"])
        code, data = run(self.world, d, "--json")
        queried = [q["version"] for u, b in self.world.calls if u.endswith("/querybatch")
                   for q in b["queries"]]
        self.assertEqual(queried[-1], "2.9.9")

    def test_unreadable_ref_is_exit_2(self):
        d = self.repo()
        code, text = run(self.world, d, "--ref", "no-such-ref")
        self.assertEqual(code, 2)
        self.assertIn("no-such-ref", text)

    def test_unknown_lockfile_version_is_exit_2(self):
        d = self.repo({"pnpm-lock.yaml": "lockfileVersion: '6.0'\n"})
        code, text = run(self.world, d)
        self.assertEqual(code, 2)
        self.assertIn("lockfileVersion", text)


class FindingTests(Base):
    def setUp(self):
        super().setUp()
        self.d = self.repo()

    def only(self, data):
        self.assertEqual(len(data["findings"]), 1, data)
        return data["findings"][0]

    def test_merge_osv_and_maintainer_into_one(self):
        w = self.world
        w.osv = {"github.com/acme/widget/v2": ["GO-2024-1", GHSA]}
        w.vulns = {"GO-2024-1": osv_vuln("GO-2024-1", [GHSA, "CVE-2024-0001"], sev=None),
                   GHSA: osv_vuln(GHSA, ["CVE-2024-0001"], sev="MODERATE")}
        w.gh = {"acme/widget": [gh_adv(sev="critical")]}
        code, data = run(w, self.d, "--json")
        f = self.only(data)
        self.assertEqual(f["severity"], "critical")
        self.assertEqual(f["sources"], ["maintainer", "osv"])
        self.assertEqual(set(f["ids"]), {"GO-2024-1", GHSA, "CVE-2024-0001"})
        self.assertEqual((f["fixed"], f["direct"], f["file"]), ("2.3.1", True, "go.mod"))
        self.assertEqual(code, 1)

    def test_maintainer_only_is_called_out(self):
        self.world.gh = {"acme/widget": [gh_adv()]}
        code, data = run(self.world, self.d, "--json")
        self.assertEqual(self.only(data)["sources"], ["maintainer"])
        code, text = run(self.world, self.d)
        self.assertIn("only the maintainer", text)
        self.assertIn("fix released", text)

    def test_monorepo_advisory_for_another_package_is_not_ours(self):
        self.world.gh = {"acme/widget": [gh_adv(name="github.com/acme/widget/other/v2"),
                                         gh_adv(ghsa="GHSA-xxxx-yyyy-zzzz", eco="npm", name="widget")]}
        code, data = run(self.world, self.d, "--json")
        # a path below our module may be its own module: check by hand, never a finding
        self.assertEqual((code, data["findings"]), (0, []))
        self.assertEqual([h["id"] for h in data["check_by_hand"]], [GHSA])
        self.assertEqual(data["other_packages"], {"acme/widget": 1})

    def test_advisory_naming_no_package_goes_to_check_by_hand(self):
        a = gh_adv()
        a["vulnerabilities"] = []
        self.world.gh = {"acme/widget": [a]}
        code, data = run(self.world, self.d, "--json")
        self.assertEqual(data["findings"], [])
        self.assertEqual(data["check_by_hand"][0]["id"], GHSA)

    def test_go_name_without_major_suffix_matches(self):
        self.world.gh = {"acme/widget": [gh_adv(name="https://github.com/acme/widget")]}
        code, data = run(self.world, self.d, "--json")
        self.assertEqual(len(data["findings"]), 1)

    def test_unparseable_range_goes_to_check_by_hand_with_raw_text(self):
        self.world.gh = {"acme/widget": [gh_adv(rng="the old releases")]}
        code, data = run(self.world, self.d, "--json")
        self.assertEqual(data["findings"], [])
        self.assertEqual(data["check_by_hand"][0]["range"], "the old releases")
        code, text = run(self.world, self.d)
        self.assertIn("check by hand", text)
        self.assertIn("the old releases", text)

    def test_patch_list_below_our_version_means_already_patched(self):
        self.world.gh = {"acme/widget": [gh_adv(rng=">= 1.0.0", patched="v2.1.0, v1.9.9")]}
        code, data = run(self.world, self.d, "--json")
        self.assertEqual((code, data["findings"], data["check_by_hand"]), (0, [], []))
        self.world.gh = {"acme/widget": [gh_adv(rng=">= 1.0.0", patched="v1.9.9")]}
        code, data = run(self.world, self.d, "--json")
        self.assertEqual(data["check_by_hand"][0]["reason"], "patched releases are all on other release lines")

    def test_range_not_covering_our_version_is_dropped(self):
        self.world.gh = {"acme/widget": [gh_adv(rng="< 2.0.0")]}
        code, data = run(self.world, self.d, "--json")
        self.assertEqual((data["findings"], data["check_by_hand"]), ([], []))

    def test_exit_codes_fixed_vs_no_fix(self):
        self.world.gh = {"acme/widget": [gh_adv(rng="<= 2.3.0", patched="")]}
        code, data = run(self.world, self.d, "--json")
        self.assertEqual((code, self.only(data)["fixed"]), (0, None))
        code, text = run(self.world, self.d)
        self.assertIn("no fix yet", text)
        self.world.gh = {"acme/widget": [gh_adv(sev="medium")]}
        self.assertEqual(run(self.world, self.d)[0], 0)
        self.world.gh = {"acme/widget": [gh_adv(sev="high")]}
        self.assertEqual(run(self.world, self.d)[0], 1)

    def test_medium_is_counted_not_listed_in_text(self):
        self.world.gh = {"acme/widget": [gh_adv(sev="medium")]}
        code, text = run(self.world, self.d)
        self.assertIn("1 medium", text)
        self.assertNotIn("maintainer title", text)
        code, data = run(self.world, self.d, "--json")
        self.assertEqual(self.only(data)["severity"], "medium")

    def test_kev_flag(self):
        self.world.gh = {"acme/widget": [gh_adv()]}
        self.world.kev = ["CVE-2024-0001"]
        code, data = run(self.world, self.d, "--json")
        self.assertTrue(self.only(data)["kev"])
        self.world.kev = ["CVE-1999-0001"]
        self.assertFalse(self.only(run(self.world, self.d, "--json")[1])["kev"])

    def test_withdrawn_skipped(self):
        w = self.world
        w.osv = {"github.com/acme/widget/v2": [GHSA]}
        w.vulns = {GHSA: osv_vuln(GHSA, withdrawn="2024-06-01T00:00:00Z")}
        w.gh = {"acme/widget": [gh_adv(ghsa="GHSA-wwww-wwww-wwww", withdrawn_at="2024-06-01T00:00:00Z")]}
        code, data = run(w, self.d, "--json")
        self.assertEqual((code, data["findings"]), (0, []))

    def test_failed_source_is_exit_2_and_still_prints(self):
        w = self.world
        w.osv = {"github.com/acme/widget/v2": [GHSA]}
        w.vulns = {GHSA: osv_vuln(GHSA)}
        w.down = ["api.github.com"]
        code, text = run(w, self.d)
        self.assertEqual(code, 2)
        self.assertIn(GHSA, text)
        self.assertIn("api.github.com", text)

    def test_osv_down_is_exit_2_never_no_advisory(self):
        self.world.down = ["api.osv.dev"]
        code, text = run(self.world, self.d)
        self.assertEqual(code, 2)
        self.assertNotIn("no advisories", text.lower())

    def test_kev_down_is_exit_2(self):
        self.world.down = ["cisa.gov"]
        self.assertEqual(run(self.world, self.d)[0], 2)

    def test_exit_2_wins_over_1(self):
        self.world.gh = {"acme/widget": [gh_adv()]}
        self.world.down = ["cisa.gov"]
        self.assertEqual(run(self.world, self.d)[0], 2)

    def test_repository_404_is_not_checked_not_a_failure(self):
        self.world.gh = {"acme/widget": 404}
        code, data = run(self.world, self.d, "--json")
        self.assertEqual(code, 0)
        self.assertEqual(data["failures"], [])
        self.assertEqual(data["not_checked"][0]["package"], "github.com/acme/widget/v2")

    def test_unmappable_go_module_is_not_checked_with_reason(self):
        d = self.repo_other = make_repo(self.tmp, {"go.mod": "module m\nrequire example.net/lib v1.0.0\n"}, "r2")
        info = "https://proxy.golang.org/example.net/lib/@v/v1.0.0.info"
        self.world.extra = {info: {"Version": "v1.0.0", "Origin": {"VCS": "git", "URL": "https://git.example.net/lib"}}}
        code, data = run(self.world, d, "--json")
        self.assertEqual(code, 0)
        self.assertIn("git.example.net", data["not_checked"][0]["reason"])

    def test_registry_maps_npm_and_pypi_to_a_repository(self):
        d = make_repo(self.tmp, {
            "package-lock.json": json.dumps({"lockfileVersion": 3, "packages": {
                "": {"dependencies": {"@s/lib": "1"}}, "node_modules/@s/lib": {"version": "1.0.0"}}}),
            "uv.lock": 'version = 1\n\n[[package]]\nname = "pylib"\nversion = "1.0"\n'
                       'source = { registry = "https://pypi.org/simple" }\n\n[[package]]\nname = "app"\nversion = "0"\n'
                       'source = { virtual = "." }\ndependencies = [\n    { name = "pylib" },\n]\n',
        }, "r3")
        self.world.extra = {
            "https://registry.npmjs.org/@s%2Flib/1.0.0": {"repository": {"type": "git", "url": "git+https://github.com/s/mono.git", "directory": "lib"}},
            "https://pypi.org/pypi/pylib/1.0/json": {"info": {"project_urls": {"Source": "https://github.com/py/lib"}}},
        }
        self.world.gh = {"s/mono": [gh_adv(name="@s/lib", eco="npm", rng="< 1.0.1", patched="1.0.1"),
                                    gh_adv(ghsa="GHSA-1111-1111-1111", cve=None, name="@s/other", eco="npm")],
                         "py/lib": [gh_adv(ghsa="GHSA-2222-2222-2222", cve=None, name="PyLib", eco="pip",
                                           rng="<= 1.0", patched="1.1")]}
        code, data = run(self.world, d, "--json")
        self.assertEqual(sorted(f["package"] for f in data["findings"]), ["@s/lib", "pylib"])

    def test_empty_result_names_packages_and_sources(self):
        code, text = run(self.world, self.d)
        self.assertEqual(code, 0)
        self.assertIn("1 packages", text)
        for s in ("OSV", "KEV", "maintainer"):
            self.assertIn(s, text)

    def test_text_most_severe_first(self):
        self.world.gh = {"acme/widget": [gh_adv(sev="high"),
                                         gh_adv(ghsa="GHSA-2222-2222-2222", cve=None, sev="critical")]}
        code, text = run(self.world, self.d)
        self.assertLess(text.index("GHSA-2222-2222-2222"), text.index(GHSA))


class OsvTests(unittest.TestCase):
    def test_batches_of_1000_and_paging(self):
        calls = []

        def fake(url, body=None):
            calls.append(body)
            res = []
            for q in body["queries"]:
                if q["package"]["name"] == "p0" and "page_token" not in q:
                    res.append({"vulns": [{"id": "A"}], "next_page_token": "t"})
                elif q["package"]["name"] == "p0":
                    assert q["page_token"] == "t"
                    res.append({"vulns": [{"id": "B"}]})
                else:
                    res.append({})
            return 200, {"results": res}, ""

        keys = [("npm", "p%d" % i, "1.0.0") for i in range(1500)]
        fail = []
        with mock.patch.object(adv, "fetch", fake):
            got = adv.osv_ids(keys, fail)
        self.assertEqual(got[keys[0]], {"A", "B"})
        self.assertEqual(fail, [])
        self.assertTrue(all(len(b["queries"]) <= 1000 for b in calls))
        self.assertEqual([len(b["queries"]) for b in calls], [1000, 501])


def lock(deps, packages):
    packages = dict({"": {"dependencies": deps}}, **packages)
    return json.dumps({"lockfileVersion": 3, "packages": packages})


class TokenTests(unittest.TestCase):
    def serve(self, handler):
        srv = http.server.HTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return "http://127.0.0.1:%d/" % srv.server_address[1]

    def test_token_is_not_sent_across_a_redirect(self):
        seen = []

        class Target(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append(self.headers.get("Authorization"))
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"[]")

            def log_message(self, *a):
                pass

        other = self.serve(Target)

        class Redirector(Target):
            def do_GET(self):
                seen.append(self.headers.get("Authorization"))
                self.send_response(302)
                self.send_header("Location", other)
                self.end_headers()

        first = self.serve(Redirector)
        with mock.patch.object(adv, "GH_HOST", "127.0.0.1"), mock.patch.object(adv, "_token", ["SECRET"]), \
                mock.patch.dict(os.environ, {"no_proxy": "*"}):
            self.assertEqual(adv.fetch(first)[1], [])
        self.assertEqual(seen, ["Bearer SECRET", None])

    def test_paging_link_to_another_host_is_not_followed(self):
        for link in ("https://evil.example/next", "http://api.github.com/next",
                     "https://api.github.com:8443/next"):
            calls = []

            def fake(url, body=None):
                calls.append(url)
                return 200, [], '<%s>; rel="next"' % link

            with mock.patch.object(adv, "fetch", fake), self.assertRaises(adv.FetchError):
                adv.gh_advisories("a/b")
            self.assertEqual(len(calls), 1)

    def test_gh_token_is_asked_for_github_com(self):
        done = mock.Mock(stdout="tok\n")
        with mock.patch.object(adv, "_token", []), mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch.object(adv.shutil, "which", lambda n: "/bin/gh"), \
                mock.patch.object(adv.subprocess, "run", return_value=done) as run_:
            self.assertEqual(adv.github_token(), "tok")
        self.assertEqual(run_.call_args[0][0], ["gh", "auth", "token", "--hostname", "github.com"])


BAD = "\x1b[1A\x1b]52;c;x\x07\r\x7f\x9b2K\nFAKE"


class ControlCharacterTests(Base):
    def assert_clean(self, text):
        self.assertEqual([hex(ord(c)) for c in text if c != "\n" and (ord(c) < 32 or 127 <= ord(c) < 160)], [])
        self.assertNotIn("\nFAKE", text)

    def test_control_characters_never_reach_the_screen(self):
        d = make_repo(self.tmp, {"sub\x1b[2K/go.mod": GOMOD}, "re\x1bpo")
        a = gh_adv()
        a["summary"] = "title" + BAD
        b = gh_adv(ghsa="GHSA-2222-2222-2222", cve=None, rng="range" + BAD)
        self.world.gh = {"acme/widget": [a, b]}
        code, text = run(self.world, d)
        self.assert_clean(text)
        self.assertIn("title\\x1b[1A", text)
        self.world.gh = {"acme/widget": 404}
        self.assert_clean(run(self.world, d)[1])
        self.assert_clean(run(self.world, d, "--ref", "no" + BAD)[1])  # the failure lines

    def test_json_escapes_the_c1_range(self):
        a = gh_adv()
        a["summary"] = "title" + BAD
        self.world.gh = {"acme/widget": [a]}
        out = io.StringIO()
        with mock.patch.object(adv, "fetch", self.world), mock.patch.object(adv, "go_env", lambda n: {}):
            adv.main(["--json", str(self.repo())], out=out)
        self.assert_clean(out.getvalue())


class CrashTests(Base):
    def test_incomplete_read_is_a_fetch_error(self):
        with mock.patch.object(adv.urllib.request, "urlopen", side_effect=http.client.IncompleteRead(b"x")):
            with self.assertRaises(adv.FetchError):
                adv.fetch("https://api.osv.dev/v1/vulns/x")

    def test_osv_record_without_id_is_exit_2(self):
        record = osv_vuln("GO-1")
        del record["id"]
        self.world.osv = {"github.com/acme/widget/v2": ["GO-1"]}
        self.world.vulns = {"GO-1": record}
        code, text = run(self.world, self.repo())
        self.assertEqual(code, 2)
        self.assertIn("OSV GO-1", text)

    def test_unreadable_own_version_is_exit_2(self):
        d = self.repo({"uv.lock": 'version = 1\n\n[[package]]\nname = "pylib"\nversion = "1!2.0"\n'
                                  'source = { registry = "https://pypi.org/simple" }\n'})
        self.world.osv = {"pylib": ["PYSEC-1"]}
        self.world.vulns = {"PYSEC-1": osv_vuln("PYSEC-1", name="pylib", eco="PyPI")}
        code, text = run(self.world, d)
        self.assertEqual(code, 2)
        self.assertIn("OSV PYSEC-1", text)
        self.assertIn("1!2.0", text)

    def test_any_other_crash_is_one_line_and_exit_2(self):
        with mock.patch.object(adv, "render", side_effect=RuntimeError("boom\nmore")):
            code, text = run(self.world, self.repo())
        self.assertEqual(code, 2)
        self.assertEqual(text.count("\n"), 1)
        self.assertIn("RuntimeError: boom", text)


class UnreleasedFixTests(Base):
    """A maintainer can name the patched version before it is published."""

    LATEST = "https://proxy.golang.org/github.com/acme/widget/v2/@latest"

    def scan(self, latest, down=()):
        self.world.gh["acme/widget"] = [gh_adv()]
        self.world.extra[self.LATEST] = {"Version": latest}
        self.world.down += down
        return run(self.world, self.repo())

    def test_a_fix_that_is_not_published_yet_does_not_fail_the_run(self):
        code, out = self.scan("v2.3.0")
        self.assertEqual(code, 0)
        self.assertIn("fix announced, not published yet (1)", out)
        self.assertNotIn("fix released", out)

    def test_a_later_release_carries_the_fix(self):
        code, out = self.scan("v2.4.0")
        self.assertEqual(code, 1)
        self.assertIn("fix released (1)", out)

    def test_another_major_or_an_unknown_latest_counts_as_released(self):
        self.assertTrue(adv.is_published("Go", "github.com/acme/widget/v2", "3.0.0", "v2.9.0"))
        self.assertTrue(adv.is_published("npm", "widget", "16.3.?", "16.2.0"))
        self.assertTrue(adv.is_published("npm", "widget", "1.2.3", None))
        self.assertFalse(adv.is_published("npm", "widget", "1.2.3", "1.2.2"))

    def test_a_failed_lookup_is_exit_2(self):
        self.assertEqual(self.scan("v2.3.0", ["/@latest"])[0], 2)


class ReleaseLineTests(unittest.TestCase):
    def test_two_release_lines_joined_by_a_comma(self):
        for text in (">= 13.0.0 < 14.2.25, >= 15.0.0 < 15.2.3", "< 14.2.25, >= 15.0.0 < 15.2.3"):
            for ver, want in (("13.5.0", True), ("14.2.25", False), ("15.1.0", True), ("15.2.3", False)):
                with self.subTest(text=text, ver=ver):
                    self.assertIs(adv.affected(text, ver, "npm"), want)
        # a lower bound below the upper one is a plain range written backwards, not a second line
        self.assertIs(adv.affected("< 2.0.0, >= 1.0.0", "0.9.0", "npm"), False)
        self.assertIs(adv.affected("< 2.0.0, >= 1.0.0", "1.5.0", "npm"), True)
        for text in (">= 1.0.0, >= 2.0.0", "< 1.0.0, < 2.0.0", "= 1.0.0, = 2.0.0",
                     ">= 2.0.0, < 1.0.0", "13.0.0 <= 14.0.0, 15.0.0 <= 15.2.0"):
            with self.subTest(text=text):
                self.assertIsNone(adv.affected(text, "1.5.0", "npm"))

    def test_overlapping_release_lines_with_their_own_lower_bound(self):
        text = ">=13.0.0 <15.0.8, >=15.0.0 <15.6.0, >=16.0.0 <16.1.5"
        for ver, want in (("15.0.9", True), ("16.1.0", True), ("16.4.6", False)):
            with self.subTest(ver=ver):
                self.assertIs(adv.affected(text, ver, "npm"), want)

    def test_through_after_a_lower_bound(self):
        for ver, want in (("0.135.0", False), ("0.136.0", True), ("0.144.0", True), ("0.144.1", False)):
            with self.subTest(ver=ver):
                self.assertIs(adv.affected(">= 0.136.0 through v0.144.0", ver, "npm"), want)


class AliasTests(unittest.TestCase):
    def test_npm_lock_alias_uses_the_real_name(self):
        text = lock({"string-width-cjs": "npm:string-width@4"},
                    {"node_modules/string-width-cjs": {"name": "string-width", "version": "4.2.3"}})
        self.assertEqual(adv.parse_npmlock(text), [("string-width", "4.2.3", True)])

    def test_pnpm_aliased_direct_dependency_is_direct(self):
        text = """lockfileVersion: '9.0'

importers:

  .:
    dependencies:
      string-width-cjs:
        specifier: npm:string-width@4
        version: string-width@4.2.3
      ui:
        specifier: npm:@s/ui@1
        version: '@s/ui@1.0.0(react@19.0.0)'

packages:

  string-width@4.2.3:
    resolution: {integrity: sha512-x}

  '@s/ui@1.0.0':
    resolution: {integrity: sha512-y}
"""
        self.assertEqual(sorted(adv.parse_pnpm(text)), [("@s/ui", "1.0.0", True), ("string-width", "4.2.3", True)])


class NpmrcTests(Base):
    LOCK = lock({"@corp/ui": "1", "@open/lib": "1", "left": "1"},
                {"node_modules/@corp/ui": {"version": "1.0.0"}, "node_modules/@open/lib": {"version": "1.0.0"},
                 "node_modules/left": {"version": "1.0.0"}})
    TOKEN = "//npm.corp.example/:_authToken=TOPSECRET\n"

    def setUp(self):
        super().setUp()
        self.world.extra = {"https://registry.npmjs.org/%s/1.0.0" % n: {} for n in ("left", "@open%2Flib")}

    def test_scope_registry_in_a_tracked_npmrc_is_private_in_every_folder(self):
        rc = "@corp:registry=https://npm.corp.example/\n@open:registry=https://registry.npmjs.org/\n" + self.TOKEN
        a = make_repo(self.tmp, {"package-lock.json": self.LOCK, "web/.npmrc": rc}, "a")
        other = lock({"@corp/ui": "2"}, {"node_modules/@corp/ui": {"version": "2.0.0"}})
        b = make_repo(self.tmp, {"package-lock.json": other}, "b")
        code, text = run(self.world, [a, b])
        self.assertNotIn("corp", json.dumps(self.world.calls))
        self.assertNotIn("TOPSECRET", text + json.dumps(self.world.calls))
        self.assertIn("2 private packages", text)
        self.assertIn("2 packages (2 direct)", text)

    def test_default_registry_in_npmrc_at_ref_makes_the_folder_private(self):
        d = make_repo(self.tmp, {"package-lock.json": self.LOCK, ".npmrc": "registry = https://npm.corp.example/\n"})
        (d / ".npmrc").write_text("")
        code, text = run(self.world, d, "--ref", "HEAD")
        self.assertNotIn("left", json.dumps(self.world.calls))
        self.assertIn("3 private packages", text)
        self.assertEqual(code, 2)

    def test_user_npmrc_is_read(self):
        home = Path(self.tmp) / "home"
        home.mkdir()
        (home / ".npmrc").write_text("@corp:registry=https://npm.corp.example/\n" + self.TOKEN)
        self.world.env = {"HOME": str(home)}
        code, text = run(self.world, self.repo({"package-lock.json": self.LOCK}))
        self.assertNotIn("corp", json.dumps(self.world.calls))
        self.assertIn("1 private packages", text)


class MaliciousTests(Base):
    def test_malicious_package_is_critical_and_fails(self):
        self.world.osv = {"github.com/acme/widget/v2": ["MAL-2024-1"]}
        for fixed in (None, "2.3.1"):
            self.world.vulns = {"MAL-2024-1": osv_vuln("MAL-2024-1", sev=None, fixed=fixed)}
            self.world.gh = {"acme/widget": [gh_adv()]}
            code, data = run(self.world, self.repo_named("r%s" % fixed), "--json")
            self.assertEqual(code, 1)
            self.assertEqual([f["severity"] for f in data["findings"] if f["malicious"]], ["critical"])
            code, text = run(self.world, Path(self.tmp) / ("r%s" % fixed))
            self.assertTrue(text.startswith("malicious package (1)"), text)
            self.assertEqual(text.count("MAL-2024-1"), 1)

    def repo_named(self, name):
        return make_repo(self.tmp, {"go.mod": GOMOD}, name)


class UncheckedTests(Base):
    def test_symlinked_dependency_file_is_not_read(self):
        outside = Path(self.tmp) / "outside.mod"
        outside.write_text("module m\nrequire secret.example/internal v1.0.0\n")
        d = self.repo({"README": "x"})
        os.symlink(outside, d / "go.mod")
        git(d, "add", "go.mod")
        code, text = run(self.world, d)
        self.assertNotIn("secret.example", text + json.dumps(self.world.calls))
        self.assertIn("go.mod | symlink, not read", text)

    def test_local_replace_is_counted_private(self):
        mod = "module m\nrequire example.org/lib v0.0.0\nreplace example.org/lib => ../lib\n"
        code, text = run(self.world, self.repo({"go.mod": mod}))
        self.assertIn("1 private packages", text)

    def test_old_contradiction_is_counted(self):
        self.world.gh = {"acme/widget": [gh_adv(rng=">= 1.0.0", patched="v2.1.0, v2.2.9")]}
        code, text = run(self.world, self.repo())
        self.assertIn("1 contradicting advisories older than 90 days left out", text)


class NearNameTests(Base):
    def test_other_spellings_of_our_package_are_checked_by_hand(self):
        d = self.repo()
        for name in ("github.com/acme/widget/middleware", "https://github.com/acme/widget/v2/http3",
                     "widget", "acme/widget", "widget.js"):
            with self.subTest(name=name):
                self.world.gh = {"acme/widget": [gh_adv(name=name)]}
                code, data = run(self.world, d, "--json")
                self.assertEqual((code, data["findings"]), (0, []))
                self.assertEqual(len(data["check_by_hand"]), 1)
                self.assertIn(name, data["check_by_hand"][0]["reason"])
                self.world.gh = {"acme/widget": [gh_adv(name=name, rng="< 2.0.0")]}
                self.assertEqual(run(self.world, d, "--json")[1]["check_by_hand"], [])

    def test_clearly_different_names_are_only_counted_in_json(self):
        self.world.gh = {"acme/widget": [gh_adv(name="github.com/acme/widget/v4"),
                                         gh_adv(ghsa="GHSA-2222-2222-2222", name="github.com/acme/gadget")]}
        d = self.repo()
        code, data = run(self.world, d, "--json")
        self.assertEqual((data["check_by_hand"], data["other_packages"]), ([], {"acme/widget": 2}))
        self.assertNotIn("GHSA-2222", run(self.world, d)[1])

    def test_a_named_module_of_the_scan_is_matched_there(self):
        sub_mod = "github.com/acme/widget/sub"
        d = self.repo({"go.mod": GOMOD + "require %s v1.0.0 // indirect\n" % sub_mod})
        self.world.gh = {"acme/widget": [gh_adv(name=sub_mod, rng="< 1.0.1", patched="1.0.1")]}
        code, data = run(self.world, d, "--json")
        self.assertEqual([(f["package"], f["direct"]) for f in data["findings"]], [(sub_mod, False)])
        self.assertEqual((data["check_by_hand"], data["other_packages"]), ([], {}))
        self.world.gh = {"acme/widget": [gh_adv(name=sub_mod, rng="the old ones")]}
        code, data = run(self.world, d, "--json")
        self.assertEqual([h["package"] for h in data["check_by_hand"]], [sub_mod])


class PublicTarballTests(Base):
    def test_tarball_on_a_public_registry_is_public(self):
        text = "lockfileVersion: '9.0'\n\npackages:\n"
        for name, host in (("a", "registry.npmjs.org"), ("b", "registry.yarnpkg.com"), ("c", "npm.corp.example")):
            text += "\n  %s@1.0.0:\n    resolution: {integrity: sha512-x, tarball: https://%s/t.tgz}\n" % (name, host)
        priv = []
        self.assertEqual([n for n, _, _ in adv.parse_pnpm(text, priv)], ["a", "b"])
        self.assertEqual([n for n, _ in priv], ["c"])
        self.assertEqual(adv.npmrc_private("registry=https://registry.yarnpkg.com/\n"), set())

    def test_folder_hidden_by_a_default_registry_is_exit_2_unless_private_covers_it(self):
        d = self.repo({"go.mod": GOMOD, "package-lock.json": lock({"left": "1"}, {"node_modules/left": {"version": "1.0.0"}}),
                       ".npmrc": "registry=https://npm.corp.example/\n"})
        code, text = run(self.world, d)
        self.assertEqual(code, 2)
        self.assertIn("not checked (1)", text)
        self.assertIn("default registry", text)
        self.assertIn("in: repo (.npmrc)", text)
        self.assertEqual(run(self.world, d, "--private", "left")[0], 0)


    def test_every_folder_that_loses_a_hidden_package_is_named(self):
        files = {"package-lock.json": lock({"left": "1"}, {"node_modules/left": {"version": "1.0.0"}})}
        a = make_repo(self.tmp, dict(files, **{".npmrc": "registry=https://npm.corp.example/\n"}), "a")
        b = make_repo(self.tmp, files, "b")
        code, text = run(self.world, [a, b])
        self.assertEqual(code, 2)
        self.assertIn("in: a, b (.npmrc)", text)


class UntrackedNpmrcTests(Base):
    def test_untracked_npmrc_is_read_from_disk_also_with_ref(self):
        d = self.repo({"package-lock.json": lock({"@corp/ui": "1"}, {"node_modules/@corp/ui": {"version": "1.0.0"}}),
                       ".gitignore": ".npmrc\n"})
        (d / ".npmrc").write_text("@corp:registry=https://npm.corp.example/\n//x/:_authToken=TOPSECRET\n")
        for flags in ((), ("--ref", "HEAD")):
            code, text = run(self.world, d, *flags)
            self.assertNotIn("corp", json.dumps(self.world.calls))
            self.assertNotIn("TOPSECRET", text)
            self.assertIn("1 private packages", text)


class WorkspaceTests(unittest.TestCase):
    def test_workspace_dependencies_are_direct(self):
        text = lock({}, {"apps/web": {"name": "web", "dependencies": {"next": "16", "left": "2"}},
                         "node_modules/next": {"version": "16.4.6"},
                         "node_modules/left": {"version": "1.0.0"},
                         "apps/web/node_modules/left": {"version": "2.0.0"}})
        got = {(n, v): d for n, v, d in adv.parse_npmlock(text)}
        self.assertEqual(got, {("next", "16.4.6"): True, ("left", "1.0.0"): False, ("left", "2.0.0"): True})


class UnreadFileTests(Base):
    def test_unsupported_files_are_listed_and_an_unread_folder_is_exit_2(self):
        names = ["yarn.lock", "bun.lock", "bun.lockb", "poetry.lock", "Pipfile.lock", "requirements-dev.txt",
                 "npm-shrinkwrap.json", "Cargo.lock", "Gemfile.lock", "composer.lock", "a/pom.xml", "build.gradle.kts"]
        d = self.repo({n: "x\n" for n in names})
        code, text = run(self.world, d)
        self.assertEqual(code, 2)
        self.assertNotIn("No advisories found", text)
        self.assertIn("no supported dependency file was found", text)
        for n in names:
            self.assertIn("  %s | not a file this script reads" % n, text)
        read = make_repo(self.tmp, {"go.mod": GOMOD, "yarn.lock": "x\n"}, "both")
        code, text = run(self.world, read)
        self.assertEqual(code, 0)
        self.assertIn("yarn.lock | not a file", text)

    def test_one_unread_folder_among_read_ones_is_exit_2(self):
        read = make_repo(self.tmp, {"go.mod": GOMOD}, "read")
        empty = make_repo(self.tmp, {"README": "x"}, "empty")
        code, text = run(self.world, [read, empty])
        self.assertEqual(code, 2)
        self.assertIn("empty: no supported dependency file was found", text)


class NoteTests(Base):
    def test_symlink_at_a_ref_is_listed_not_read(self):
        d = self.repo({"README": "x"})
        os.symlink("secret.example/internal", d / "go.mod")
        git(d, "add", "go.mod")
        git(d, "commit", "-q", "-m", "link")
        code, text = run(self.world, d, "--ref", "HEAD")
        self.assertEqual(code, 2)
        self.assertIn("go.mod | symlink, not read", text)

    def test_short_upper_bound_covers_the_minor(self):
        for rng, ver, want in (("<= 15.1", "15.1.4", True), ("<= 15.1", "15.2.0", False),
                               ("15.2", "15.2.2", True), ("15.2", "15.3.0", False),
                               ("< 15.1", "15.1.0", False), (">= 15.1", "15.0.9", False)):
            with self.subTest(rng=rng, ver=ver):
                self.assertIs(adv.affected(rng, ver, "npm"), want)

    def test_old_one_sided_range_with_a_patch_below_us_is_counted(self):
        d = self.repo()
        a = gh_adv(rng=">=1, >=2", patched="2.1.0")
        self.world.gh = {"acme/widget": [a]}
        code, data = run(self.world, d, "--json")
        self.assertEqual((data["old_contradictions"], data["check_by_hand"]), (1, []))
        a["published_at"] = datetime.date.today().isoformat()
        self.assertEqual(len(run(self.world, d, "--json")[1]["check_by_hand"]), 1)
        a["published_at"] = "2024-01-01"
        a["vulnerabilities"][0]["patched_versions"] = "2.9.0"  # above us: stays a row
        self.assertEqual(len(run(self.world, d, "--json")[1]["check_by_hand"]), 1)


class WildcardFixTests(Base):
    def test_wildcard_patch_on_a_newer_minor_is_reported_as_written(self):
        self.world.gh = {"acme/widget": [gh_adv(rng="< 2.5.0", patched="2.5.?"),
                                         gh_adv(rng="< 2.3.1", patched="2.3.1")]}
        code, data = run(self.world, self.repo(), "--json")
        self.assertEqual((code, [f["fixed"] for f in data["findings"]]), (1, ["2.3.1"]))
        self.world.gh = {"acme/widget": [gh_adv(rng="< 2.5.0", patched="2.5.x")]}
        code, data = run(self.world, make_repo(self.tmp, {"go.mod": GOMOD}, "w"), "--json")
        self.assertEqual((code, [f["fixed"] for f in data["findings"]]), (1, ["2.5.x"]))


if __name__ == "__main__":
    unittest.main()
