# Security policy

## Reporting a vulnerability

Please report security problems privately, not in a public issue. Use **Report a vulnerability** on the repository's [Security tab](https://github.com/leashjay/ha-contact-energy/security), which opens a private advisory that only the maintainer can see.

Include what you found, how to reproduce it, and the version you tested. Once a fix is released, the advisory is published and you're credited unless you'd rather not be.

## Supported versions

Only the latest release gets security fixes. Update to it before reporting.

## What the integration handles

- Your Contact Energy email address and password are stored in Home Assistant's config entry, like any other integration's credentials, and are only ever sent to Contact Energy's API (`api.contact-digital-prod.net`) over HTTPS.
- The integration doesn't log your email address, password, login token or API responses.
- `CONTACT_ENERGY_API_KEY` in `api.py` is the public key Contact's own web app uses, not a secret.
