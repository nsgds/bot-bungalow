# Security

## Reporting a vulnerability

Please report security issues privately through GitHub's
[private vulnerability reporting](https://docs.github.com/en/code-security/security-advisories/guidance-on-reporting-and-writing-information-about-vulnerabilities/privately-reporting-a-security-vulnerability)
(the **Security** tab → *Report a vulnerability*), not as a public issue.

This is a personal project maintained in spare time; expect a considered reply
rather than a fast one.

## The threat model, stated plainly

Bungalow has **no login of its own**. It authenticates nobody. It reads the
identity a reverse proxy injects into request headers and trusts it completely.
Everything else — per-user isolation, admin rights — is derived from those
headers on every request.

That design puts two requirements on the deployer, and **both are load-bearing**.
Getting either wrong does not degrade security; it removes it entirely.

1. **The proxy must strip client-supplied copies of the identity headers before
   injecting its own.** If a client can send its own `X-Forwarded-User`, it can
   be any user, including an admin.
2. **Bungalow must not be reachable except through that proxy.** Bind it to
   loopback or an internal network. Anyone who can reach the app directly can
   set the headers themselves, so direct reachability is equivalent to
   unauthenticated admin access.

The shipped `compose.yml` binds `127.0.0.1` for exactly this reason.
`BUNGALOW_SINGLE_USER` mode bypasses header auth altogether and trusts every
request — it is for local use and demos, and must never be exposed on a
network.

## What isolation does and does not protect

Per-user isolation is enforced at the application layer. Every conversation,
message and draft query is scoped to the requesting uid, and there is
deliberately no admin route — API or UI — that reads another user's history.

It does **not** protect against someone with shell access to the host, who can
read the SQLite database directly. Genuinely admin-proof privacy would require
client-side encryption, which is incompatible with a server that relays
plaintext to a model. Deploy accordingly.

## Trust boundaries worth knowing

- **Endpoint URLs are admin-supplied by design.** Admins already control the
  deployment, so this is not a privilege boundary. Non-admins can never
  influence what URL the server fetches.
- **Endpoint API keys are stored in the database**, not in this repo, and are
  masked in admin API responses.
- **Model output is untrusted.** It is rendered as sanitised markdown with form
  controls and inline styles forbidden, and a Content-Security-Policy is served
  alongside.
- **`{BUNGALOW_DATA_DIR}` is the only copy of all user data.** Back it up.
