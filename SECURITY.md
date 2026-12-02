# Security policy

## Reporting a vulnerability

Please report security problems privately, not in a public issue. Use **Report a vulnerability** on the repository's [Security tab](https://github.com/leashjay/ha-contact-energy/security), which opens a private advisory that only the maintainer can see. Security reports are looked at before anything else.

Include what you found, how to reproduce it, and the version you tested. Once a fix is released, the advisory is published and you're credited unless you'd rather not be.

## Supported versions

Only the latest release gets security fixes. Update to it before reporting.

## How the integration handles your Contact Energy login

Everyone who installs this integration runs it with their Contact Energy password, so these are the rules the code follows:

- **Storage:** the email address and password are stored in Home Assistant's config entry (`/config/.storage/core.config_entries`), in plain text, like every Home Assistant integration's credentials. Contact has no long-lived token the integration could keep instead. Anyone with access to the Home Assistant files or an unencrypted backup can read them, so keep backups encrypted.
- **Network:** the password is only sent to Contact Energy's API (`api.contact-digital-prod.net`) over HTTPS, to sign in. The sign-in token and session are only sent back to the same API, and only held in memory.
- **Refused passwords:** once Contact refuses the password, the integration never sends it again; Home Assistant asks the user to sign in again. This avoids locking the Contact account with repeated attempts.
- **Logs and errors:** the integration logs status codes, dates and error types only. It never logs the email address, password, token, session, account or contract numbers, or Contact's responses, at any log level. The config entry's title is "Contact Energy", not the email address, so Home Assistant's own setup messages don't include it either.
- **Diagnostics:** **Download diagnostics** gives the options and how updates are going, with the title, email address, password, the entry's unique ID (the email address) and the account hash redacted. It has the type of the last error but not its text, and never the token, session, account or contract numbers, or Contact's responses. Tests check this.
- **Personal data:** from Contact's customer details the integration keeps only the account and contract numbers it needs to request usage, in memory. The config entry stores only a SHA-256 hash of the entry ID and account number, so Reconfigure can check a new login is for the same account. It never requests, stores or logs the premise address or other account details. Tests check this.
- **What's shipped:** the release zip contains only the integration. It has no third-party Python dependencies (`requests` comes with Home Assistant).
- **Checking a release:** releases are only built from commits that passed CI, and each zip has a signed build provenance attestation. To check a downloaded `contact_energy.zip` was built by this repository's release workflow, run `gh attestation verify contact_energy.zip -R leashjay/ha-contact-energy`. Add `--source-ref refs/tags/v2.3.0` (with the version you downloaded) to check it was built from that version's tag. The release workflow only builds a release from a tag on `main`. Betas (versions with a `b`, such as `2.3.0b1`) are the exception: they're built from a pull request's branch, before review is finished, so only install one if you're helping test it.
- **Debug logging:** the integration's own debug logs follow the rules above. If you also turn on debug logging for `urllib3` or `requests` yourself, those libraries log request URLs, which include the account and contract numbers, so don't share such logs publicly.
- **API key:** `API_KEYS` in `api.py` are the keys Contact's own website sends with every request (the `x-api-key` in its JavaScript). They identify the web app, not a user, and aren't secrets.

## For contributors

- Never commit `.env`, `config/` (the local Home Assistant's storage holds your login) or `raw_data/` (your real usage data). All are gitignored.
- Test data must be made up. Don't paste real responses, account numbers or addresses into tests, issues or pull requests.
- Don't add logging of responses, exception text from requests, or any field of the login. Keep diagnostics to settings and update state: redact the email and password with `async_redact_data`, and never add the token, session, account or contract numbers, exception text or responses.
- Releases are built by the release workflow from tags on `main`; tags and published releases can't be changed (see [MAINTAINING.md](MAINTAINING.md)).
