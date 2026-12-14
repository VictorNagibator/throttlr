# Security policy

## Supported versions

throttlr is pre-1.0: only the latest release gets fixes.

| Version | Supported |
| ------- | --------- |
| 0.1.x   | yes       |
| < 0.1   | no        |

## Reporting a vulnerability

Please do not open a public issue. Report it privately through
[GitHub's private vulnerability reporting](https://github.com/VictorNagibator/throttlr/security/advisories/new)
instead.

Include what you can: the affected version, the backend (memory or Redis, and
the server version), a minimal reproduction and the impact you see. Examples of
what counts here: a way to bypass a limit, a way for one client to exhaust
another client's limit or the backend, or a way to make the Redis scripts
misbehave with crafted keys or rates.

You will get an answer within a week. Once a fix is released, the advisory is
published with credit to you, unless you prefer otherwise.
