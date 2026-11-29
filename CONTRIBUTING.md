# Contributing

Bug reports, ideas and pull requests are welcome.

This integration is maintained in spare time, in periodic batches rather than day to day. Issues and pull requests can wait a few weeks for a reply; security reports are looked at first.

- **Bugs and feature requests:** [open an issue](https://github.com/leashjay/ha-contact-energy/issues/new/choose) using one of the templates.
- **Security problems:** don't open an issue. See [SECURITY.md](SECURITY.md).

## Pull requests

1. Fork the repo and branch from `main`.
2. Make your change, with tests for any change to the integration's code.
3. Update the README if the change affects setup, behaviour or troubleshooting.
4. Run the same checks as CI:

   ```bash
   bash scripts/lint            # fixes what Ruff can, then formats
   python -m pytest tests/
   ```

5. Open the pull request and fill in the template. If you can, test against a live Home Assistant and say which account type you used.

The code targets Python 3.14, as Home Assistant does. The tests never contact Contact Energy. The **Development** notes in the README's **Contributing** section cover the dev container and running a local Home Assistant.

## Keep your login out of the repo

Your Contact Energy login and real usage data end up in a few local files while you develop. All of them are gitignored; never commit or share them:

- `.env`, which the dev scripts read.
- `config/.storage/core.config_entries`, where the local Home Assistant stores the login you set up the integration with.
- `raw_data/`, which holds real usage data captured by `scripts/capture_usage_fixtures.py`. Redact anything you copy from it into a test.

## Licence

Contributions are made under the project's [MIT License](LICENSE).
