# Security Policy

## Reporting a vulnerability

Please do **not** open a public issue for security problems.
Use GitHub's private reporting instead: open the **Security** tab of this repository and choose **Report a vulnerability**.
Include what you found, how to reproduce it, and the impact. You can expect an acknowledgement within a few days.

## Scope and secrets

- This project ships **no real credentials, client data or lead lists**. Everything under examples/samples is fictional.
- Configuration is read from environment variables (see `.env.example` where present). Never commit a real `.env`.
- If you find a secret in this repository or its history, report it privately so it can be rotated.
