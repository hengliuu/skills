# Review a diff from the attacker's side

The ordinary review asks whether the change does what it should. This one asks what the
change gives to someone who wants something else. It runs in addition to that review, on
diffs that touch a security surface, and it is read only.

## Surfaces

Sign-in and sign-out, SSO and SAML, sessions, cookies, tokens and one-time codes. Roles and
permissions. Any filter that keeps one customer's data from another. Uploads, downloads and
exports. New routes, server actions and webhooks. Raw SQL, templates, shell and file paths.
Security headers, CORS, rate limits. Outbound calls. Config and its validation. Logging of
user input. Any dependency change. The project's own list wins.

## Method

1. **List the entry points the diff adds or changes.** For each one, answer from the code, with
   `file:line`:
   - Who can reach it: anyone, a signed-in user, one role, an internal service?
   - What do they control: which fields, headers, cookies, file bytes, how large, how often?
   - What happens before the first check: parsing, decoding, decompression, a database read, a
     signature check? Work done before a check is work an anonymous client can order.
2. **Follow each controlled value to where it acts**: a query, a path, a URL, a template, a log
   line, a redirect, another user's screen. Stop at the check that really constrains it. A
   client-side check is not one.
3. **Try the neighbours of the happy path** on paper, then in a targeted local test:
   - another tenant's id, another role, no session, an expired or already used token
   - the same request twice, in parallel, out of order, with a step skipped
   - a repeated parameter, an unknown field, an empty, huge or deeply nested value
   - a failing dependency: does the check fail open?
4. **Ask what the change removes.** A deleted check, a widened type, a caught error that is now
   ignored, a default that became permissive. Removed lines hide more holes than added ones.
5. **For a dependency change**, read what the new version accepts or refuses differently, and run
   the [advisory](advisory.md) mode on the new version. Check that only the intended modules
   moved.
6. **Look at the trace it leaves.** Would the defenders see this being abused? A refusal that is
   not logged is invisible. A log line with a token in it is a finding.

## Reporting

Report in the form of `role-reviewer`: verdict, then findings by severity with `file:line`, the
concrete scenario, the evidence and the smallest fix. In addition, for each finding:

- **Precondition**: anonymous, any user, one role, or an insider. This decides severity more
  than the bug class does.
- **What it costs us**: read data, change data, act as someone, or stop the service.
- **The negative test** that fails today and pins the fix.

A finding without a path from an attacker's input to an effect is a note. Say plainly which
surfaces of the diff you checked and found clean, and which you could not judge from the code
(edge rules, network, configuration), with the question to ask and whom.
