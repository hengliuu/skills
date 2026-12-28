#!/usr/bin/env python3
"""Find published advisories for the dependencies of git checkouts, before scanners know them.

Usage: advisories.py [--ref REF] [--json] [--private GLOB]... DIR [DIR...]

Reads go.mod, pnpm-lock.yaml (v9), package-lock.json (v2/v3) and uv.lock of every tracked
file in each DIR (at REF with `git show`, else from the working tree; node_modules and
vendor are skipped), then asks three sources:

  1. OSV (api.osv.dev) for every package.
  2. The maintainer's own GitHub security advisories for every direct dependency. A
     scanner learns of an advisory days after the maintainer publishes it.
  3. CISA KEV, only to flag findings whose CVE is exploited in the wild.

Privacy: only package names and versions leave this machine (to OSV, the Go module
proxy, the npm registry, PyPI, GitHub and CISA). No source code, paths or file contents
are sent. A private package is never sent anywhere, and it is dropped once, before any
source is asked. --private is the sure way to keep a name in; the rest is detection.
Private means: it matches GOPRIVATE or GONOPROXY (environment first, then
`go env`; comma separated globs matched against a path prefix with as many elements as the
pattern, as Go does), or a repeatable `--private GLOB` (any ecosystem, e.g. `@acme/*`), or
its lockfile entry resolves to git, a file, a link, a workspace folder or a registry other
than the public one, or ~/.npmrc, DIR/.npmrc or a tracked .npmrc below DIR gives its scope (or
the default) a registry other than the public ones (registry.npmjs.org, registry.yarnpkg.com). Only the registry lines of an .npmrc are
used, never the token lines. Only a count is reported. A GitHub token (GITHUB_TOKEN, GH_TOKEN or `gh auth token`) is sent only to
api.github.com and never printed. Nothing is cached on disk.

Exit codes: 0 nothing high or critical with a published fix (a fix the maintainer only
announced is listed on its own), 1 at least one, or a malicious
package (OSV MAL- record, fixed release or not), 2 a source
or file could not be read, a DIR had no supported dependency file, or a default registry hid
npm packages (the findings that were read are still printed; 2 wins over 1).

What it does not see: a transitive package is checked against OSV only (the maintainer's
repository is asked for direct dependencies), and an advisory known only to a commercial
or national database is not found. The go and toolchain lines of go.mod are not checked:
use govulncheck for the standard library. It adds to a scanner and does not replace it.

Python standard library only, Python 3.9 or newer.
"""

from __future__ import annotations

import argparse
import datetime
import fnmatch
import http.client
import json
import operator
import os
import re
import shutil
import subprocess
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

OSV = "https://api.osv.dev/v1"
GH_HOST = "api.github.com"
GH = "https://%s/repos/" % GH_HOST
KEV_URL = "https://www.cisa.gov/sites/default/files/feeds/known_exploited_vulnerabilities.json"
SEV_RANK = {"critical": 4, "high": 3, "medium": 2, "low": 1, "unknown": 0}
OSV_SEV = {"critical": "critical", "high": "high", "moderate": "medium", "medium": "medium", "low": "low"}
GH_ECO = {"Go": "go", "npm": "npm", "PyPI": "pip"}
SKIP_DIRS = {"node_modules", "vendor"}
CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
NPMRC = re.compile(r"""^\s*(?:(@[^\s:=]+):)?registry\s*=\s*["']?([^"'\s;#]+)""")
OLD = {"old": True}  # from_maintainer: a contradiction too old to list, only counted
OTHER = {"other": True}  # from_maintainer: the advisory names another package
PUBLIC_NPM = ("registry.npmjs.org", "registry.yarnpkg.com")
PUBLIC_URL = tuple("https://%s/" % h for h in PUBLIC_NPM)
UNREAD = re.compile(r"^(yarn\.lock|bun\.lockb?|poetry\.lock|Pipfile\.lock|requirements.*\.txt|npm-shrinkwrap\.json|"
                    r"Cargo\.lock|Gemfile\.lock|composer\.lock|pom\.xml|build\.gradle.*)$")


class FetchError(Exception):
    pass


class ParseError(Exception):
    pass


SOFT = (FetchError, KeyError, TypeError, ValueError, AttributeError, IndexError)

# ---------------------------------------------------------------- network (the seam)

_token = []
_token_lock = threading.Lock()


def github_token():
    with _token_lock:
        if not _token:
            t = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or ""
            if not t and shutil.which("gh"):
                try:
                    t = subprocess.run(["gh", "auth", "token", "--hostname", "github.com"], capture_output=True, text=True,
                                       timeout=10).stdout.strip()
                except (OSError, subprocess.SubprocessError):
                    t = ""
            _token.append(t)
        return _token[0]


def fetch(url, body=None):
    """GET (POST with a JSON body) -> (status, parsed JSON, Link header). 404 is returned,
    every other failure raises FetchError. One retry on a network error or a 5xx."""
    headers = {"Accept": "application/json", "User-Agent": "blue-team-advisories"}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    token = ""
    if urllib.parse.urlparse(url).hostname == GH_HOST:
        headers["Accept"] = "application/vnd.github+json"
        headers["X-GitHub-Api-Version"] = "2022-11-28"
        token = github_token()
    err = None
    for _ in range(2):
        try:
            req = urllib.request.Request(url, data=data, headers=headers)
            if token:  # urllib would copy a normal header to wherever a redirect points
                req.add_unredirected_header("Authorization", "Bearer " + token)
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.status, json.loads(r.read().decode("utf-8")), r.headers.get("Link") or ""
        except urllib.error.HTTPError as e:
            if e.code in (404, 410):
                return 404, None, ""
            limited = e.code == 429 or (e.code == 403 and e.headers.get("X-RateLimit-Remaining") == "0")
            err = FetchError("%s: HTTP %s%s" % (url, e.code, " (rate limited)" if limited else ""))
            if e.code < 500:
                break
        except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as e:
            err = FetchError("%s: %s" % (url, e))
    raise err


def get200(url, body=None):
    status, data, _ = fetch(url, body)
    if status != 200:
        raise FetchError("%s: HTTP %s" % (url, status))
    return data


def par(fn, items, fail):
    """Run fn over items on a small pool -> {item: result} for the ones that worked."""
    items = list(items)

    def one(it):
        try:
            return True, fn(it)
        except SOFT as e:
            fail.append(str(e) if isinstance(e, FetchError) else
                        "%s: unexpected response (%s: %s)" % (it, type(e).__name__, e))
            return False, None

    with ThreadPoolExecutor(8) as ex:
        return {it: r for it, (ok, r) in zip(items, ex.map(one, items)) if ok}


# ---------------------------------------------------------------- versions and ranges

SEMVER = re.compile(r"^v?(\d+(?:\.\d+)*)(?:-([0-9A-Za-z.\-]+))?(?:\+[0-9A-Za-z.\-]+)?$")
PEP = re.compile(r"^v?(\d+(?:\.\d+)*)(?:[-_.]?(a|b|c|rc|alpha|beta|pre|preview)[-_.]?(\d*))?"
                 r"(?:[-_.]?(?:post|rev|r)[-_.]?(\d*))?(?:[-_.]?dev[-_.]?(\d*))?(?:\+[a-z0-9.]+)?$")
PRE_RANK = {"a": 0, "alpha": 0, "b": 1, "beta": 1, "c": 2, "rc": 2, "pre": 2, "preview": 2}


def _main(s):
    t = tuple(int(x) for x in s.split("."))
    while t and t[-1] == 0:
        t = t[:-1]
    return t


def vkey(v, eco):
    """Sort key: semver for Go and npm, PEP 440 (without epochs) for PyPI. Raises ValueError."""
    v = v.strip()
    if eco == "PyPI":
        m = PEP.match(v.lower())
        if not m:
            raise ValueError(v)
        main, pre, pre_n, post, dev = m.groups()
        if pre:
            pre_k = (PRE_RANK[pre], int(pre_n or 0))
        else:
            pre_k = (-1, 0) if dev is not None and post is None else (9, 0)
        return (_main(main), pre_k, -1 if post is None else int(post or 0),
                10 ** 9 if dev is None else int(dev or 0))
    m = SEMVER.match(v)
    if not m:
        raise ValueError(v)
    if m.group(2) is None:
        return (_main(m.group(1)), 1, ())
    idents = tuple((0, int(x), "") if x.isdigit() else (1, 0, x) for x in m.group(2).split("."))
    return (_main(m.group(1)), 0, idents)


OPS = {">=": operator.ge, "<=": operator.le, ">": operator.gt, "<": operator.lt, "=": operator.eq}


HYPHEN = re.compile(r"v?(\S+)\s+(?:-|through)\s+v?(\S+)", re.I)
WILD = re.compile(r"^(\d+)(?:\.(\d+))?\.[xX*?]$")
SHORT = re.compile(r"^(\d+)(?:\.(\d+))?$")
COMPARATOR = re.compile(r"(>=|<=|=>|=<|==|=|>|<)?\s*v?([^\s,<>=]+)")


def parse_range(text, eco):
    """Free text -> list of alternatives, each a list of (op, version) that must all hold.
    `;` and `||` separate alternatives; `,`, `and` and spaces join comparators. None when it
    cannot be read."""
    if not text or not text.strip():
        return None
    t = text.strip()
    if t.lower().rstrip(".") in ("all versions", "all", "*", "any"):
        return [[]]
    parts = []
    for part in re.split(r"\|\||;", t):
        part = re.sub(r"(>=?\s*v?[^\s,<>=]+)\s+through\s+", r"\1 <= ", part, flags=re.I)
        parts += [">=%s <=%s" % m.groups() for m in HYPHEN.finditer(part)]  # "1.0 - 1.2" stands alone
        part = HYPHEN.sub(" ", part)
        if part.strip(" ,"):
            parts.append(re.sub(r"\band\b", ",", part))
    alts = []
    for part in parts:
        if COMPARATOR.sub("", part).strip(" ,"):
            return None
        toks = COMPARATOR.findall(part)
        comps = []
        for i, (op, ver) in enumerate(toks):
            op = {"=>": ">=", "=<": "<=", "==": "="}.get(op, op)
            if not op:  # "10.0.0 <= 12.0.10" opens a range, a lone "1.2.3" is that version
                op = ">=" if i == 0 and len(toks) > 1 and toks[1][0] in ("<", "<=", "=<") else "="
            # "<= 15.1" and a lone "15.2" mean the whole line, like "15.1.x"
            w = WILD.match(ver) or (op in ("<=", "=") and SHORT.match(ver))
            if w:  # the unknown part could be anything: read it on the side that covers more
                lo = w.group(1) + ("." + w.group(2) if w.group(2) else "")
                hi = str(int(w.group(1)) + 1) if not w.group(2) else "%s.%d" % (w.group(1), int(w.group(2)) + 1)
                if op == "=":
                    comps += [(">=", lo), ("<", hi)]
                elif op in (">", ">="):
                    comps.append((">=", lo))
                else:
                    comps.append(("<", hi))
                continue
            try:
                vkey(ver, eco)
            except ValueError:
                return None
            comps.append((op, ver))
        lines = release_lines(comps, eco)
        if lines is None:
            return None
        alts += lines
    return alts or None


def release_lines(comps, eco):
    """Comparators joined by a comma or a space -> alternatives. A lower bound after an upper
    bound starts the next release line if this line has its own lower bound or the new one is at
    or above that upper bound (else "< 2.0, >= 1.0" is one range). None when AND or OR is not clear."""
    lines = [[]]
    for op, ver in comps:
        upper = [v for o, v in lines[-1] if o in ("<", "<=")]
        if op in (">", ">=") and upper and (lines[-1][0][0] in (">", ">=") or vkey(ver, eco) >= vkey(upper[0], eco)):
            lines.append([])
        lines[-1].append((op, ver))
    for line in lines:
        ops = [o[0] for o, _ in line]
        if len(ops) > 1 and (sorted(ops) != ["<", ">"] or
                             vkey(dict((o[0], v) for o, v in line)[">"], eco) >
                             vkey(dict((o[0], v) for o, v in line)["<"], eco)):
            return None
    return lines


def affected(text, version, eco):
    """True, False, or None when the range text or the version cannot be read."""
    alts = parse_range(text, eco)
    if alts is None:
        return None
    try:
        v = vkey(version, eco)
        return any(all(OPS[op](v, vkey(x, eco)) for op, x in alt) for alt in alts)
    except ValueError:
        return None


def pick_fixed(text, version, eco):
    """patched_versions free text -> (fixed version or None, status). A maintainer lists one
    patch per release line, so prefer the line we are on: a patch above us on our minor, then
    one at or below us on it (we have it), then the same for our major, then any above.
    status: ok, already (patched on our line), unreadable, other (only other lines are patched)."""
    if not text or not text.strip():
        return None, "ok"
    ours, above, below = vkey(version, eco), [], []
    for tok in re.split(r"[,;|]+|\s+or\s+", text):
        tok = re.sub(r"^[<>=~^\s]*v?", "", tok.strip())
        w = WILD.match(tok)
        try:
            if w and w.group(2):  # "16.3.?": some patch of that minor
                k = vkey("%s.%s.0" % w.groups(), eco)
                if k[0][:2] == (ours[0] + (0, 0))[:2]:
                    return None, "unreadable"  # it may be above or below us
            else:
                k = vkey(tok, eco) if tok else None
        except ValueError:
            continue
        if k:
            (above if k > ours else below).append((k, tok))
    if not above and not below:
        return None, "unreadable"

    def line(pool, n):
        return [p for p in pool if (p[0][0] + (0, 0))[:n] == (ours[0] + (0, 0))[:n]]

    for n in (2, 1):
        if line(above, n):
            return min(line(above, n))[1], "ok"
        if line(below, n):
            return None, "already"
    return (min(above)[1], "ok") if above else (None, "other")


def _norm(eco, name):
    name = re.sub(r"^https?://", "", name.strip()).rstrip("/")
    if eco == "PyPI":
        return re.sub(r"[-_.]+", "-", name.lower()), None
    if eco == "npm":
        return name.lower(), None
    name = re.sub(r"\.git$", "", name.lower())
    m = re.match(r"^(.*)/v(\d+)$", name)
    return (m.group(1), m.group(2)) if m and int(m.group(2)) >= 2 else (name, None)


def same_pkg(eco, ours, theirs):
    """Does the name in an advisory mean our package? A Go advisory may omit /vN."""
    (b1, n1), (b2, n2) = _norm(eco, ours), _norm(eco, theirs)
    return b1 == b2 and (n2 is None or n1 == n2)


def near_name(eco, ours, theirs, repo):
    """Another spelling of our package, or something below it (which may be its own module)?"""
    base = _norm(eco, ours)[0]
    t = re.sub(r"^https?://", "", theirs.strip().lower()).rstrip("/")
    if t.startswith(base + "/"):
        return not re.match(r"^v\d+$", t[len(base) + 1:])  # another major is another module
    repo = repo.lower()
    short = repo.split("/")[-1]
    return t in (repo, short, "github.com/" + repo) or t in [n + x for n in (base, short) for x in (".js", "-js", "js")]


# ---------------------------------------------------------------- dependency files

def parse_gomod(text, priv=None):
    reqs, repl, block = [], {}, None
    for raw in text.splitlines():
        code = raw.split("//", 1)[0].strip()
        if not code:
            continue
        if block and code == ")":
            block = None
            continue
        if not block:
            m = re.match(r"^(require|replace)\s*\($", code)
            if m:
                block = m.group(1)
                continue
            m = re.match(r"^(require|replace)\s+(.*)$", code)
            if not m:
                continue
            kind, code = m.group(1), m.group(2)
        else:
            kind = block
        code = code.replace('"', "")
        if kind == "require":
            p = code.split()
            reqs.append((p[0], p[1], "// indirect" not in raw))
        elif "=>" in code:
            left, right = (s.split() for s in code.split("=>", 1))
            if len(right) == 2:  # a replacement by a local path has no version to check
                repl[(left[0], left[1] if len(left) > 1 else None)] = (right[0], right[1])
            else:
                repl[(left[0], left[1] if len(left) > 1 else None)] = None
    out = []
    for name, ver, direct in reqs:
        r = repl.get((name, ver), repl.get((name, None), False))
        if r is None:  # a local path; the marker is no real version, so it only counts
            if priv is not None:
                priv.append((name, "local replace"))
            continue
        out.append((r[0], r[1], direct) if r else (name, ver, direct))
    return out


def parse_pnpm(text, priv=None):
    m = re.search(r"^lockfileVersion:\s*['\"]?([\d.]+)", text, re.M)
    if not m or not m.group(1).startswith("9."):
        raise ParseError("unsupported pnpm lockfileVersion %s (only 9.x is read)" % (m.group(1) if m else "(none)"))
    section, group, name, direct, pkgs, cur = None, None, None, set(), [], None
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip())
        if indent == 0:
            section = s.rstrip(":")
            continue
        if section == "importers":
            if indent == 4 and s in ("dependencies:", "devDependencies:", "optionalDependencies:"):
                group = s
            elif indent == 4:
                group = None
            elif group and indent == 6 and s.endswith(":"):
                name = s[:-1].strip("'\"")
            elif group and indent == 8 and s.startswith("version:") and name:
                ver = s[8:].strip().strip("'\"").split("(")[0]
                alias = re.match(r"^(@?[^@:]+)@(\d.*)$", ver)  # "string-width@4.2.3"
                if alias:
                    direct.add(alias.groups())
                elif ver[:1].isdigit():
                    direct.add((name, ver))
        elif section == "packages" and indent == 2 and s.endswith(":"):
            m = re.match(r"^(@?[^@]+)@(.+)$", s[:-1].strip("'\""))
            cur = [m.group(1), m.group(2).split("(")[0], False] if m else None
            if cur:
                pkgs.append(cur)
        elif section == "packages" and indent == 4 and cur and s.startswith("resolution:"):
            url = re.search(r"tarball:\s*['\"]?([^\s,'\"}]+)", s)
            cur[2] = any(x in s for x in ("type: git", "repo:", "directory:")) or bool(
                url and not url.group(1).startswith(PUBLIC_URL))
    for n, v, private in pkgs:
        if private or not v[:1].isdigit():
            if priv is not None:
                priv.append((n, v))
    return [(n, v, (n, v) in direct) for n, v, private in pkgs if v[:1].isdigit() and not private]


def parse_npmlock(text, priv=None):
    data = json.loads(text)
    if data.get("lockfileVersion") not in (2, 3):
        raise ParseError("unsupported package-lock lockfileVersion %s (only 2 and 3 are read)"
                         % data.get("lockfileVersion"))
    pk = data.get("packages") or {}
    direct = set()  # the entries the root and the workspaces resolve their own dependencies to
    for path, p in pk.items():
        if "node_modules/" in path:
            continue
        for k in ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies"):
            for dep in p.get(k) or {}:
                folder = path
                while folder and folder + "/node_modules/" + dep not in pk:
                    folder = folder.rpartition("/")[0]
                direct.add((folder + "/" if folder else "") + "node_modules/" + dep)
    out = []
    for path, p in pk.items():
        if not path or not (p.get("link") or p.get("version")):
            continue
        name = p.get("name") or path.rsplit("node_modules/", 1)[-1]
        res = p.get("resolved") or ""
        if (p.get("link") or "node_modules/" not in path
                or (res and not res.startswith(PUBLIC_URL))):
            if priv is not None:
                priv.append((name, p.get("version") or ""))
            continue
        out.append((name, p["version"], path in direct))
    return out


def parse_uv(text, priv=None):
    pkgs, cur = [], None
    for line in text.splitlines():
        if line.strip() == "[[package]]":
            cur = {"deps": set(), "root": False}
            pkgs.append(cur)
        elif cur is not None:
            m = re.match(r'^(name|version)\s*=\s*"(.*)"$', line)
            if m and not line.startswith(" "):
                cur[m.group(1)] = m.group(2)
            elif re.match(r"^source\s*=\s*\{\s*(virtual|editable)\s*=", line):
                cur["root"] = True
            elif line.startswith("source") and not re.search(
                    r'registry\s*=\s*"https://(pypi\.org|files\.pythonhosted\.org)/', line):
                cur["private"] = True
            for d in re.findall(r'\{\s*name\s*=\s*"([^"]+)"', line):
                cur["deps"].add(d)
    direct = set()
    for p in pkgs:
        if p["root"]:
            direct |= p["deps"]
    for p in pkgs:
        if p.get("private") and not p["root"] and priv is not None:
            priv.append((p["name"], p.get("version", "")))
    return [(p["name"], p["version"], p["name"] in direct)
            for p in pkgs if not p["root"] and "version" in p and not p.get("private")]


FILES = {"go.mod": ("Go", parse_gomod), "pnpm-lock.yaml": ("npm", parse_pnpm),
         "package-lock.json": ("npm", parse_npmlock), "uv.lock": ("PyPI", parse_uv)}


def git(d, *args):
    r = subprocess.run(["git", "-C", d] + list(args), capture_output=True, text=True, timeout=120)
    if r.returncode:
        raise FetchError("%s: git %s: %s" % (d, " ".join(args), r.stderr.strip()))
    return r.stdout


def npmrc_private(text):
    """.npmrc -> globs of the npm names served by a registry other than the public one. Every
    other line, tokens included, is dropped here."""
    found = (NPMRC.match(line) for line in text.splitlines())
    return {m.group(1) + "/*" if m.group(1) else "*" for m in found
            if m and urllib.parse.urlparse(m.group(2)).hostname not in PUBLIC_NPM}


def read(d, rel, ref):
    if ref:
        return git(d, "show", "%s:%s" % (ref, rel))
    with open(os.path.join(d, rel), encoding="utf-8") as f:
        return f.read()


def scan(d, ref, occ, fail, priv, npmrc, skipped):
    try:  # usually git-ignored because it holds a token, so read it from disk even with --ref
        npmrc.setdefault(d, set()).update(npmrc_private(read(d, ".npmrc", None)))
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as e:
        fail.append("%s: .npmrc: %s" % (d, e))
    links = set()
    try:
        if ref:
            names = []
            for entry in filter(None, git(d, "ls-tree", "-r", "-z", ref).split("\0")):
                meta, rel = entry.split("\t", 1)
                names.append(rel)
                if meta.startswith("120000 "):
                    links.add(rel)
        else:
            names = git(d, "ls-files", "-z").split("\0")
            links = {n for n in names if os.path.islink(os.path.join(d, n))}
    except (FetchError, OSError, subprocess.SubprocessError) as e:
        fail.append(str(e))
        return
    seen = False
    for rel in names:
        parts = rel.split("/")
        if parts[-1] == ".npmrc" and not SKIP_DIRS & set(parts):
            try:
                npmrc.setdefault(d, set()).update(npmrc_private(read(d, rel, ref)))
            except FileNotFoundError:
                pass
        if SKIP_DIRS & set(parts):
            continue
        why = "not a file this script reads" if UNREAD.match(parts[-1]) else None
        if parts[-1] in FILES and rel in links:  # may point outside the checkout
            why = "symlink, not read"
        if why:
            skipped.append({"package": rel, "version": "", "dir": d, "file": rel, "reason": why})
            continue
        if parts[-1] not in FILES:
            continue
        eco, parser = FILES[parts[-1]]
        seen = True
        try:
            text = read(d, rel, ref)
            found = []
            for name, ver, direct in parser(text, found):
                occ.setdefault((eco, name, ver), []).append((d, rel, direct))
            priv.update((eco, n, v) for n, v in found)
        except (FetchError, OSError, ParseError, ValueError, KeyError, IndexError, AttributeError,
                subprocess.SubprocessError) as e:
            fail.append("%s: %s: %s" % (d, rel, e))
    if not seen:
        fail.append("%s: no supported dependency file was found and read" % d)


# ---------------------------------------------------------------- private packages

def go_env(names):
    """`go env NAME...` -> {name: value}. Empty when go is not installed."""
    if not shutil.which("go"):
        return {}
    r = subprocess.run(["go", "env"] + list(names), capture_output=True, text=True, timeout=30)
    if r.returncode:
        raise FetchError("go env %s failed: %s" % (" ".join(names), r.stderr.strip()))
    return dict(zip(names, r.stdout.split("\n")))


def private_globs(extra):
    names = ("GOPRIVATE", "GONOPROXY")
    vals = {n: os.environ[n] for n in names if n in os.environ}
    missing = [n for n in names if n not in vals]
    if missing:
        vals.update(go_env(missing))
    return [g.strip() for v in list(vals.values()) + [",".join(extra)] for g in v.split(",") if g.strip()]


def is_private(eco, name, globs):
    """Go's rule: a glob matches a path prefix that has as many elements as the glob."""
    name = name if eco == "Go" else name.lower()
    parts = name.split("/")
    for g in globs:
        g = g if eco == "Go" else g.lower()
        n = len(g.split("/"))
        if n <= len(parts) and fnmatch.fnmatchcase("/".join(parts[:n]), g):
            return True
    return False


# ---------------------------------------------------------------- sources

def osv_ids(keys, fail):
    """OSV querybatch (1000 queries per request, follows next_page_token) -> {key: {ids}}."""
    out = {k: set() for k in keys}
    pending = [(k, None) for k in keys]
    while pending:
        batch, pending = pending[:1000], pending[1000:]
        queries = []
        for (eco, name, ver), tok in batch:
            q = {"package": {"name": name, "ecosystem": eco}, "version": ver.lstrip("v")}
            if tok:
                q["page_token"] = tok
            queries.append(q)
        try:
            res = get200(OSV + "/querybatch", {"queries": queries})["results"]
            if len(res) != len(batch):
                raise FetchError("%s/querybatch: %d answers for %d queries" % (OSV, len(res), len(batch)))
            for (k, _), r in zip(batch, res):
                out[k] |= {v["id"] for v in r.get("vulns") or []}
                if r.get("next_page_token"):
                    pending.append((k, r["next_page_token"]))
        except SOFT as e:
            fail.append(str(e) if isinstance(e, FetchError) else "OSV querybatch: unexpected response (%s)" % e)
    return out


def osv_fixed(d, key):
    eco, name, ver = key
    ours, found = vkey(ver, eco), []
    for a in d.get("affected") or []:
        p = a.get("package") or {}
        if p.get("ecosystem") != eco or not same_pkg(eco, name, p.get("name", "")):
            continue
        for r in a.get("ranges") or []:
            intro = None
            for e in r.get("events") or []:
                try:
                    if "introduced" in e:
                        intro = e["introduced"]
                    elif "fixed" in e and vkey(e["fixed"], eco) > ours and (
                            intro in (None, "0") or vkey(intro, eco) <= ours):
                        found.append(e["fixed"])
                except ValueError:
                    pass
    return min(found, key=lambda f: vkey(f, eco)) if found else None


def osv_record(d, key):
    if d.get("withdrawn"):
        return None
    sev = OSV_SEV.get(str((d.get("database_specific") or {}).get("severity", "")).lower(), "unknown")
    title = d.get("summary") or (d.get("details") or "").strip().split("\n")[0]
    return {"ids": {d["id"]} | set(d.get("aliases") or []), "severity": sev, "title": title,
            "fixed": osv_fixed(d, key), "published": (d.get("published") or "")[:10], "source": "osv"}


NOT_OWNERS = {"sponsors", "orgs", "apps", "marketplace", "settings", "topics", "features", "users",
              "about", "enterprise", "collections", "login", "notifications", "issues", "pulls",
              "search", "trending", "explore", "security", "organizations", "readme"}


def alias_severity(records, fail):
    """OSV entries without a severity (the Go database) take it from a GHSA alias record."""
    want = sorted({i for rs in records.values() for r in rs if r["severity"] == "unknown"
                   for i in r["ids"] if i.startswith("GHSA-")})

    def one(i):
        status, data, _ = fetch("%s/vulns/%s" % (OSV, i))
        return None if status != 200 else OSV_SEV.get(
            str((data.get("database_specific") or {}).get("severity", "")).lower())

    sev = par(one, want, fail)
    for rs in records.values():
        for r in rs:
            if r["severity"] == "unknown":
                r["severity"] = max((sev.get(i) or "unknown" for i in r["ids"]), key=SEV_RANK.get)


def gh_repo(url, bare=False):
    if not url:
        return None
    m = re.search(r"github\.com[/:]([^/\s]+)/([^/\s#?]+?)(?:\.git)?(?:[/#?]|$)", url)
    m = m or re.match(r"^github:([\w-]+)/([\w.-]+)$", url) or (bare and re.match(r"^([\w-]+)/([\w.-]+)$", url))
    return "%s/%s" % (m.group(1), m.group(2)) if m and m.group(1).lower() not in NOT_OWNERS else None


def map_repo(key):
    """Direct dependency -> ("owner/repo", None) or (None, why not)."""
    eco, name, ver = key
    if eco == "Go":
        m = re.match(r"^github\.com/([^/]+)/([^/]+)", name)
        if m:
            return "%s/%s" % m.groups(), None
        status, data, _ = fetch("https://proxy.golang.org/%s/@v/%s.info" % (go_path(name), ver))
        if status != 200:
            return None, "module proxy has no record of %s %s" % (name, ver)
        url = (data.get("Origin") or {}).get("URL")
        if not url:
            return None, "module proxy records no origin repository"
        return gh_repo(url), None if gh_repo(url) else "origin repository is not on GitHub (%s)" % url
    if eco == "npm":
        status, data, _ = fetch("https://registry.npmjs.org/%s/%s" % (urllib.parse.quote(name, safe="@"), ver))
        if status != 200:
            return None, "npm registry has no record of %s %s" % (name, ver)
        repo = data.get("repository")
        url = repo if isinstance(repo, str) else (repo or {}).get("url")
        r = gh_repo(url, bare=True)
        return r, None if r else ("repository field is not a GitHub repository (%s)" % url if url
                                  else "package declares no repository")
    status, data, _ = fetch("https://pypi.org/pypi/%s/%s/json" % (urllib.parse.quote(name), ver))
    if status != 200:
        return None, "PyPI has no record of %s %s" % (name, ver)
    info = data.get("info") or {}
    urls = sorted((info.get("project_urls") or {}).items(),
                  key=lambda kv: 0 if re.search(r"source|repo|code", kv[0], re.I) else 1)
    for url in [u for _, u in urls] + [info.get("home_page")]:
        if gh_repo(url):
            return gh_repo(url), None
    return None, "no GitHub repository in the PyPI project_urls"


def go_path(name):
    return re.sub(r"[A-Z]", lambda c: "!" + c.group().lower(), name)


def latest_version(item):
    """(ecosystem, name) -> the newest published version, or None when the registry has no record."""
    eco, name = item
    if eco == "Go":
        _, data, _ = fetch("https://proxy.golang.org/%s/@latest" % go_path(name))
        return data and data["Version"]
    if eco == "npm":
        _, data, _ = fetch("https://registry.npmjs.org/%s/latest" % urllib.parse.quote(name, safe="@"))
        return data and data["version"]
    _, data, _ = fetch("https://pypi.org/pypi/%s/json" % urllib.parse.quote(name))
    return data and data["info"]["version"]


def is_published(eco, name, fixed, latest):
    """A maintainer may name the patched version before it is out. In doubt the fix counts as published."""
    try:
        fix, new = vkey(fixed, eco), vkey(latest or "", eco)
    except ValueError:
        return True
    if eco == "Go" and max(fix[0][:1] or (0,)) > max(new[0][:1] + (1,)):
        return True  # the next major is another module path, @latest does not see it
    return new >= fix


def gh_advisories(repo):
    """All published advisories of a repository (None on 404)."""
    url, out = GH + repo + "/security-advisories?state=published&per_page=100", []
    for _ in range(50):
        status, data, link = fetch(url)
        if status == 404:
            return None
        out += data
        m = re.search(r'<([^>]+)>;\s*rel="next"', link or "")
        if not m:
            break
        url = m.group(1)
        if urllib.parse.urlsplit(url)[:2] != ("https", GH_HOST):
            raise FetchError("%s: next page is not on https://%s, not followed" % (repo, GH_HOST))
    return out


def old_enough(published, days=90):
    try:
        return (datetime.date.today() - datetime.date.fromisoformat(published[:10])).days > days
    except (TypeError, ValueError):
        return False


def named_packages(a):
    return [v for v in a.get("vulnerabilities") or []
            if (v.get("package") or {}).get("name") and (v["package"].get("ecosystem") or "other") != "other"]


def one_sided(text):
    """">=15, >=16": several bounds in one direction, which cannot be read."""
    text = str(text or "")
    ops = [op[:1] for op, _ in COMPARATOR.findall(text)]
    return len(ops) > 1 and set(ops) in ({">"}, {"<"}) and not COMPARATOR.sub("", text).strip(" ,")


def from_maintainer(key, a, repo="", scanned=()):
    """One repository advisory against one package -> (record or None, check-by-hand or None).
    scanned: the package names of this scan in the same ecosystem, matched under their own name."""
    eco, name, ver = key
    if a.get("withdrawn_at") or a.get("state") == "withdrawn":
        return None, None
    aid = a.get("ghsa_id") or a.get("cve_id") or "(no id)"
    named = named_packages(a)
    if not named:
        return None, {"id": aid, "range": "", "reason": "advisory of the repository names no package"}
    same_eco = [v for v in named if v["package"]["ecosystem"] == GH_ECO[eco]]
    mine = [v for v in same_eco if same_pkg(eco, name, v["package"]["name"])]
    if not mine:
        close = [v for v in same_eco if near_name(eco, name, v["package"]["name"], repo)
                 and not any(same_pkg(eco, n, v["package"]["name"]) for n in scanned)]
        if not close:
            return None, OTHER
        close = [v for v in close if affected(v.get("vulnerable_version_range"), ver, eco) is not False]
        return None, {"id": aid, "range": "; ".join(str(v.get("vulnerable_version_range")) for v in close),
                      "reason": "advisory names it %s" % ", ".join(v["package"]["name"] for v in close)
                      } if close else None
    hit = [v for v in mine if affected(v.get("vulnerable_version_range"), ver, eco)]
    if not hit:
        raw = [v for v in mine if affected(v.get("vulnerable_version_range"), ver, eco) is None]
        if raw and old_enough(a.get("published_at")) and all(
                one_sided(v.get("vulnerable_version_range"))
                and pick_fixed(v.get("patched_versions"), ver, eco)[1] == "already" for v in raw):
            return None, OLD
        return None, ({"id": aid, "range": "; ".join(str(v.get("vulnerable_version_range")) for v in raw),
                       "reason": "version range not understood"} if raw else None)
    fixed, status = pick_fixed(hit[0].get("patched_versions"), ver, eco)
    if status == "already":
        if old_enough(a.get("published_at")):
            return None, OLD
        return None, {"id": aid, "reason": "range covers this version but a patch at or below it is listed",
                      "range": "range: %s; patched_versions: %s" % (
                          hit[0].get("vulnerable_version_range"), hit[0].get("patched_versions"))}
    if status != "ok":
        return None, {"id": aid, "range": "patched_versions: %s" % hit[0].get("patched_versions"),
                      "reason": "patched version not understood" if status == "unreadable"
                      else "patched releases are all on other release lines"}
    ids = {a.get(k) for k in ("ghsa_id", "cve_id")} | {i.get("value") for i in a.get("identifiers") or []}
    return {"ids": {i for i in ids if i}, "severity": a.get("severity") if a.get("severity") in SEV_RANK else "unknown",
            "title": a.get("summary") or "", "fixed": fixed,
            "published": (a.get("published_at") or "")[:10], "source": "maintainer"}, None


# ---------------------------------------------------------------- merge and report

def merge(key, records):
    groups = []
    for r in records:
        hit = [g for g in groups if g["ids"] & r["ids"]]
        new = {"ids": set(r["ids"]), "recs": [r]}
        for g in hit:
            groups.remove(g)
            new["ids"] |= g["ids"]
            new["recs"] += g["recs"]
        groups.append(new)
    eco = key[0]
    out = []
    for g in groups:
        recs = g["recs"]
        fixes = [r["fixed"] for r in recs if r["fixed"]]
        malicious = any(i.startswith("MAL-") for i in g["ids"])
        out.append({
            "ecosystem": eco, "package": key[1], "version": key[2],
            "severity": "critical" if malicious else max((r["severity"] for r in recs), key=SEV_RANK.get),
            "malicious": malicious,
            "ids": sorted(g["ids"], key=lambda i: (not i.startswith("GHSA"), not i.startswith("CVE"), i)),
            "title": next((r["title"] for r in sorted(recs, key=lambda r: r["source"] != "maintainer")
                           if r["title"]), ""),
            "fixed": min(fixes, key=lambda f: vkey(re.sub(r"\.[xX*?]$", ".0", f), eco)) if fixes else None,
            "sources": sorted({r["source"] for r in recs}),
            "published": min((r["published"] for r in recs if r["published"]), default=""),
        })
    return out


def short_names(dirs):
    """Shortest trailing folder names that stay unique: {dir: name}."""
    parts = {d: os.path.abspath(d).strip(os.sep).split(os.sep) for d in set(dirs)}
    out = {}
    for d, p in parts.items():
        for k in range(1, len(p) + 1):
            name = "/".join(p[-k:])
            if sum("/".join(q[-k:]) == name for q in parts.values()) == 1 or k == len(p):
                out[d] = name
                break
    return out


def clean(text):
    """Third parties write titles, ranges, URLs and file names: no control byte reaches the screen."""
    return CONTROL.sub(lambda m: "\\x%02x" % ord(m.group()), text)


def render(rep):
    L = []
    sn = short_names([r["dir"] for k in ("findings", "check_by_hand", "not_checked") for r in rep[k]])

    def group(rows, key):
        g = {}
        for r in rows:
            g.setdefault(key(r), []).append(r)
        return list(g.values())

    def places(rows):
        by_file = {}
        for r in rows:
            by_file.setdefault(r["file"], []).append(sn[r["dir"]])
        return "in: " + "; ".join("%s (%s)" % (", ".join(sorted(set(d))), f) for f, d in sorted(by_file.items()))

    def f_line(rows):
        f = rows[0]
        label = "SEVERITY UNKNOWN" if f["severity"] == "unknown" else f["severity"].upper()
        bits = ["%s %s %s" % (label, f["package"], f["version"]),
                "fixed in %s" % f["fixed"] if f["fixed"] else "no fix", ", ".join(f["ids"]), f["title"]]
        if f["kev"]:
            bits.append("[KEV: exploited in the wild]")
        if f["sources"] == ["maintainer"]:
            bits.append("[only the maintainer's repository lists it]")
        bits += ["direct" if any(r["direct"] for r in rows) else "transitive", f["published"], places(rows)]
        return "  " + " | ".join(str(b) for b in bits if b)

    shown = [f for f in rep["findings"] if SEV_RANK[f["severity"]] >= 3 or f["kev"] or f["severity"] == "unknown"]
    rank = lambda f: (0 if f["severity"] == "critical" else 1 if f["severity"] == "high" else  # noqa: E731
                      2 if f["severity"] == "unknown" else 3, f["package"])
    groups = sorted(group(shown, lambda f: (f["package"], f["version"], tuple(f["ids"]))), key=lambda g: rank(g[0]))
    safe = [g for g in groups if not g[0]["malicious"]]
    for title, rows in (("malicious package", [g for g in groups if g[0]["malicious"]]),
                        ("fix released", [g for g in safe if g[0]["fix_published"]]),
                        ("fix announced, not published yet", [g for g in safe if g[0]["fixed"]
                                                              and not g[0]["fix_published"]]),
                        ("no fix yet", [g for g in safe if not g[0]["fixed"]])):
        if rows:
            L += ["%s (%d)" % (title, len(rows))] + [f_line(g) for g in rows] + [""]
    hand = group(rep["check_by_hand"], lambda h: (h["package"], h["version"], h["id"], h["reason"], h["range"]))
    if hand:
        L.append("check by hand (%d)" % len(hand))
        L += ["  %s %s | %s | %s | %s" % (g[0]["package"], g[0]["version"], g[0]["id"],
                                         g[0]["reason"] + (" (%s)" % g[0]["range"] if g[0]["range"] else ""), places(g))
              for g in hand] + [""]
    nc = group(rep["not_checked"], lambda n: (n["package"], n["version"], n["reason"]))
    if nc:
        L.append("not checked (%d)" % len(nc))
        L += ["  %s | %s | %s" % (" ".join(filter(None, (g[0]["package"], g[0]["version"]))), g[0]["reason"],
                                 places(g)) for g in nc] + [""]
    low = {}
    for f in rep["findings"]:
        if 0 < SEV_RANK[f["severity"]] < 3:
            c = low.setdefault(f["dir"], {})
            c[f["severity"]] = c.get(f["severity"], 0) + 1
    if low:
        L.append("lower severity, not listed (--json lists them): " + "; ".join(
            "%s: %s" % (sn[d], ", ".join("%d %s" % (n, s) for s, n in sorted(c.items(), key=lambda x: -SEV_RANK[x[0]])))
            for d, c in sorted(low.items())))
        L.append("")
    if rep["failures"]:
        L += ["could not be read (%d), exit 2" % len(rep["failures"])] + ["  " + m for m in rep["failures"]] + [""]
    c = rep["checked"]
    if not (shown or rep["check_by_hand"] or rep["not_checked"] or low or rep["failures"]):
        L.append("No advisories found.")
    if rep["old_contradictions"]:
        L.append("%d contradicting advisories older than 90 days left out (range covers the version, patch "
                 "at or below it)." % rep["old_contradictions"])
    if c["private"]:
        L.append("%d private packages not sent anywhere." % c["private"])
    L.append("Checked %d packages (%d direct) in %d folders against OSV, %d maintainer repositories on GitHub, "
             "CISA KEV." % (c["packages"], c["direct"], c["folders"], c["repositories"]))
    return "\n".join(clean(x) for x in L) + "\n"


def main(argv=None, out=None):
    out = out or sys.stdout
    try:
        return report(argv, out)
    except Exception as e:  # a traceback would exit 1, which reads as a finding
        out.write(clean("advisories.py failed, conclude nothing from this run: %s: %s"
                        % (type(e).__name__, e)) + "\n")
        return 2


def report(argv, out):
    ap = argparse.ArgumentParser(description="Published advisories for the dependencies of git checkouts.")
    ap.add_argument("--ref", help="git ref to read the dependency files at (default: working tree)")
    ap.add_argument("--json", action="store_true", help="JSON output, with every severity")
    ap.add_argument("--private", action="append", default=[], metavar="GLOB",
                    help="never send packages matching this glob (repeatable; also GOPRIVATE, GONOPROXY)")
    ap.add_argument("dirs", metavar="DIR", nargs="+")
    args = ap.parse_args(argv)
    if args.ref and args.ref.startswith("-"):
        ap.error("--ref must not start with a dash")

    try:
        globs = private_globs(args.private)
    except (FetchError, OSError, subprocess.SubprocessError) as e:
        out.write("cannot read GOPRIVATE/GONOPROXY, so nothing was sent: %s\n"
                  "Set them in the environment or pass --private.\n" % clean(str(e)))
        return 2
    try:
        with open(os.path.expanduser("~/.npmrc"), encoding="utf-8") as f:
            user_rc = npmrc_private(f.read())
    except FileNotFoundError:
        user_rc = set()
    fail, occ, priv, npmrc, skipped = [], {}, set(), {}, []
    for d in args.dirs:
        scan(d, args.ref, occ, fail, priv, npmrc, skipped)
    # A private scope is private wherever it appears, a private default only where it is set.
    scopes = user_rc.union(*npmrc.values()) - {"*"}
    priv |= {k for k in occ if is_private(k[0], k[1], globs) or (k[0] == "npm" and is_private("npm", k[1], scopes))}
    hidden = {}  # folder -> packages only its default registry keeps in: they may well be public
    for k, places in occ.items():
        if k[0] == "npm" and k not in priv:
            if "*" in user_rc or any("*" in npmrc.get(o[0], ()) for o in places):
                for d in {o[0] for o in places}:  # it is dropped everywhere, so every folder says so
                    hidden.setdefault(d, set()).add(k)
    priv.update(*hidden.values())
    skipped += [{"package": "npm packages", "version": "", "dir": d, "file": ".npmrc",
                 "reason": "a default registry in .npmrc is not the public one: %d not checked (--private for your own)"
                           % len(ks)} for d, ks in hidden.items()]
    for k in priv:  # the one place that decides: nothing below this line ever sees a private package
        occ.pop(k, None)
    keys = sorted(occ)
    where = lambda k, only_direct=False: [o for o in occ[k] if o[2] or not only_direct]  # noqa: E731

    records = {k: [] for k in keys}
    hand, notchecked = {k: [] for k in keys}, {}
    found = osv_ids(keys, fail)
    details = par(lambda i: get200("%s/vulns/%s" % (OSV, i)), sorted(set().union(*found.values())), fail)
    for k, ids in found.items():
        for i in ids:
            try:
                r = osv_record(details[i], k) if i in details else None
            except SOFT as e:
                fail.append("OSV %s: cannot read it against %s %s (%s: %s)" % (i, k[1], k[2], type(e).__name__, e))
                continue
            if r:
                records[k].append(r)
    alias_severity(records, fail)

    old, others = 0, {}
    direct = [k for k in keys if where(k, True)]
    mapped = par(map_repo, direct, fail)
    advs = par(gh_advisories, sorted({r for r, _ in mapped.values() if r}), fail)
    jobs = []  # (package, repository, advisory)
    for k, (repo, why) in mapped.items():
        if not repo:
            notchecked[k] = why
        elif repo in advs and advs[repo] is None:
            notchecked[k] = "%s: advisory endpoint answered 404" % repo
        elif repo in advs:
            jobs += [(k, repo, a) for a in advs[repo]]
    names = {e: {n for eco, n, _ in keys if eco == e} for e in GH_ECO}
    # An advisory that names another package of this scan is matched there, direct or not.
    for repo, published in advs.items():
        for a in published or []:
            try:
                theirs = [(v["package"]["ecosystem"], v["package"]["name"]) for v in named_packages(a)]
                jobs += [(k, repo, a) for k in keys if mapped.get(k, ("",))[0] != repo
                         and any(e == GH_ECO[k[0]] and same_pkg(k[0], k[1], n) for e, n in theirs)]
            except SOFT:
                pass  # the job of a direct dependency reports the shape
    ours, foreign = set(), set()
    for k, repo, a in jobs:
        try:
            rec, h = from_maintainer(k, a, repo, names[k[0]])
        except SOFT as e:
            fail.append("%s advisory %s: unexpected shape (%s)" % (repo, a.get("ghsa_id"), e))
            continue
        (foreign if h is OTHER else ours).add((repo, a.get("ghsa_id") or a.get("cve_id")))
        if rec:
            records[k].append(rec)
        if h is OLD:
            old += 1
        elif h and h is not OTHER:
            hand[k].append(h)
    for repo, _ in foreign - ours:
        others[repo] = others.get(repo, 0) + 1

    kev = set()
    try:
        kev = {v["cveID"] for v in get200(KEV_URL)["vulnerabilities"]}
    except SOFT as e:
        fail.append(str(e) if isinstance(e, FetchError) else "CISA KEV: unexpected response (%s)" % e)

    merged = {k: merge(k, records[k]) for k in keys}
    latest = par(latest_version, sorted({k[:2] for k in keys for f in merged[k]
                                         if f["fixed"] and not f["malicious"]}), fail)
    rep = {"findings": [], "check_by_hand": [], "not_checked": skipped, "failures": sorted(fail),
           "old_contradictions": old, "other_packages": others,
           "checked": {"packages": len(keys), "direct": len(direct), "folders": len(args.dirs), "private": len(priv),
                       "repositories": len({r for r, _ in mapped.values() if r})}}
    for k in keys:
        for f in merged[k]:
            f["kev"] = any(i in kev for i in f["ids"])
            f["fix_published"] = bool(f["fixed"]) and is_published(k[0], k[1], f["fixed"], latest.get(k[:2]))
            for d, rel, is_direct in where(k):
                rep["findings"].append(dict(f, dir=d, file=rel, direct=is_direct))
        for h in hand[k]:
            for d, rel, _ in where(k, True) or where(k):
                rep["check_by_hand"].append(dict(h, package=k[1], version=k[2], dir=d, file=rel))
        if k in notchecked:
            for d, rel, _ in where(k, True):
                rep["not_checked"].append({"package": k[1], "version": k[2], "dir": d, "file": rel,
                                           "reason": notchecked[k]})
    out.write(json.dumps(rep, indent=2) + "\n" if args.json else render(rep))
    if fail or hidden:
        return 2
    return int(any(f["malicious"] or (SEV_RANK[f["severity"]] >= 3 and f["fix_published"]) for f in rep["findings"]))


if __name__ == "__main__":
    sys.exit(main())
