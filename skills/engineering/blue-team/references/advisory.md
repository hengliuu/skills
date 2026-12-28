# Judge an advisory

A scanner reads versions. It cannot tell you whether the hole is reachable, and it is silent
until its database has the advisory. Both gaps are yours to close.

## See what is published

```
python3 <skill>/scripts/advisories.py [--private <glob>] [--ref <branch>] <checkout> [<checkout> ...]
```

It compares the lockfiles with OSV, the maintainers' own GitHub advisories and the CISA list of
exploited vulnerabilities, and sends only package names and versions. Name your own modules and scopes with
`--private` (repeatable, for example `--private 'git.example.com/team/*' --private '@acme/*'`), so
that not even their names leave the machine. It also reads `GOPRIVATE` and the registries in
`.npmrc`, but the flag is the sure way. Run it on the ref that is
**deployed**, not on your working copy, because that is what an attacker meets. Exit 1 means a
high or critical finding with a fixed release, or a package reported as malicious. Exit 2 means a
source failed, or a folder held no dependency file it can read, so the result is incomplete. A malicious package is an incident, not an upgrade:
go to [triage](triage.md) first. Read `check by hand` and `not checked` as open questions,
never as clean. `Fix announced, not published yet` means there is nothing to upgrade to: judge
reachability and look for a stopgap.

A green scanner is no evidence against an advisory of the last few weeks. Check that the scanner
knows it before you lean on its silence.

## Decide per finding

Work through these in order and stop at the first that settles it. Give the evidence each time.

1. **Is the version in what runs?** Compare with the deployed ref and the built artifact. A
   library in a lockfile can be missing from the binary or the image. A scan of a branch nobody
   deploys describes nothing: check which ref and commit the scanner read before you count rows.
2. **Is the vulnerable part used?** Find the call or the setting the advisory names. Check
   indirect use through a framework, build tags and defaults.
3. **Can an attacker's input get there?** Trace from the entry point, as in
   [review](review.md). Note every step they need: an account, a cookie, a second bug.
4. **What stands in the way already?** A size cap, a strict parser, a rate limit, a mode you do
   not use. Prove that it covers every path of the advisory. One advisory often lists several.
5. **What does it cost?** If it stops a service, measure it in a local test against the same
   version: CPU time and peak memory, for one request and for several at once.

| Verdict | Then |
| --- | --- |
| **Affected** | A fix branch now, with a test that fails on the old version. Name a stopgap for the time until release (edge rule, rate limit, config value) and say what it does not cover |
| **Not reachable** | Say why in one line, and still upgrade with the next batch: the scanner will block on the version later, and the next change may open the path |
| **Unknown** | Treat as affected until the open question is answered. Name who can answer it |

A finding with no fixed release stays on the list with its reason and the upstream issue. Look
for a way to drop the package before asking anyone to accept the risk.

## Upgrade without a second incident

- Take the smallest version that closes **every** open advisory of that package, including ones
  the scanner does not list yet.
- Read the release notes and the source diff for what is now refused. A stricter library can lock
  out honest users, which looks like an outage.
- Move the companions together: the toolchain version in every file that names it, the
  libraries that wrap the package, the consumers of a shared library.
- When tests fail afterwards, run them on the untouched base before you blame the upgrade or
  excuse it.

## A long scanner export

Group before judging: by ref (drop refs that are not deployed, and say so), then by package and
version, then by service. Dozens of rows are usually a handful of packages. Report the packages
with verdict and target version, the ones without a fix, and what the export does **not**
contain although you know it is open.
