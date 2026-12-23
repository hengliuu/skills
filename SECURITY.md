# Security

The hooks in this repo run on your machine with your permissions, so read them before you install.
Only the optional `jev` skill sends text to a cloud API. It needs your own key, and its hooks, `gate` and
`route` stay off until you allow a folder. A request you or the agent sends with `jev.py` directly does
not check that list.

Report a vulnerability through
[a private advisory](https://github.com/hengliuu/skills/security/advisories/new), not a public issue.
Only the latest release gets fixes.
