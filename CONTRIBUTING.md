# Contributing

Bug reports, ideas and pull requests are welcome.

- **Bugs and feature requests:** [open an issue](../../issues/new/choose). For a bug, include your Home Assistant and integration versions, whether you have electricity only or electricity and gas, and the relevant lines from the log (with your email address removed).
- **Security problems:** don't open an issue. See [SECURITY.md](SECURITY.md).

## Pull requests

1. Fork the repo and branch from `main`.
2. Make your change, with tests for any change to `api.py`, `sensor.py` or `config_flow.py`.
3. Update the README if the change affects setup, behaviour or troubleshooting.
4. Run the same checks as CI:

   ```bash
   bash scripts/lint        # ruff check --fix and ruff format
   ruff check . && ruff format --check .
   python -m pytest tests/
   ```

5. Open the pull request and fill in the template. If you could, test against a live Home Assistant and say which account type you used.

The code targets Python 3.14, as Home Assistant does. The README's **Development** section covers the dev container and running a local Home Assistant.

Never commit `.env`, `config/secrets.yaml` or anything under `raw_data/`: they hold your Contact Energy login and real usage data. Redact any real response you turn into a test fixture.

## Licence

Contributions are made under the project's [MIT License](LICENSE).
