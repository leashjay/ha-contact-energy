# Maintaining

This integration is looked after in occasional maintenance passes, not day to day. This page is the checklist for a pass, so each one is the same steps and nothing is missed. A pass takes about an hour when nothing is broken.

## Between passes

Nothing needs watching. Three things arrive by email and are worth a look when they do:

- **Security alerts** (Dependabot security updates, CodeQL, private vulnerability reports). These are the only things that shouldn't wait for the next pass.
- **A failed Validate run.** It runs every Monday and checks the integration against the latest Home Assistant and HACS rules, so a failure usually means Home Assistant changed something.
- **A failed Latest Home Assistant run.** It also runs every Monday: the tests against the newest Home Assistant test harness, rather than the version CI pins. A failure, or new deprecation warnings in its summary, means a coming Home Assistant release needs a change here.

## A maintenance pass

1. **Security tab:** read any private vulnerability reports, Dependabot alerts and CodeQL alerts first.
2. **Triage issues** labelled `needs-triage`, oldest first. For each one, either:
   - label it (`bug`, `enhancement`, `documentation`, `contact-api` if Contact changed their API) and remove `needs-triage`,
   - ask for what's missing, add `needs-info` and remove `needs-triage`, or
   - close it (`duplicate`, `wontfix`), saying why.

   Close `needs-info` issues that haven't had a reply since the last pass, with a note that they can be reopened.
3. **Pull requests:** review contributors' PRs. For a first-time contributor, GitHub may wait for you to approve the CI run (**Approve and run workflows**) before checks start.
4. **Dependabot:** merge the monthly grouped PRs once CI is green. If one fails, the failure is usually a new Ruff rule or a Home Assistant change: fix it on the Dependabot branch or close the PR and note it in an issue.
5. **Home Assistant changes:** skim the [developer blog](https://developers.home-assistant.io/blog) since the last pass for deprecations that affect custom integrations, and check the latest **Latest Home Assistant** run for deprecation warnings.
6. **Contact's API:** run `python scripts/probe_api.py` (with your login in `.env`) to check the fields the integration reads are still there. It prints status codes and field names only.
7. **Scheduled workflows:** GitHub turns scheduled workflows off after 60 days without activity in the repo. If the **Actions** tab shows Validate or Latest Home Assistant as disabled, re-enable them.
8. **Release** if `main` has changes users should get (see below).

## Releasing

1. Check CI is green on `main` and the README matches what's changed.
2. Push a version tag (lowercase `v`, three numbers):

   ```bash
   git switch main && git pull
   git tag v2.2.0
   git push origin v2.2.0
   ```

3. The **Release** workflow checks the tagged commit passed Lint, Tests, Hassfest and HACS (waiting up to 20 minutes if they're still running after a merge), stamps the version into `manifest.json`, builds `contact_energy.zip`, records a signed build provenance attestation for it, creates the release with generated notes and the zip attached, and publishes it. HACS and the Marketplace pick it up from there. If the checks failed, nothing is released: fix them, then tag a later commit.
4. Edit the release notes if they need a plain-English summary at the top.

If you push a wrong tag (a typo, or a commit that isn't on `main`, which the workflow refuses), delete it with your admin bypass (`git push origin :refs/tags/v2.2.0` and `git tag -d v2.2.0`) and tag again. If a broken release was already published, leave it and release the next patch number instead.

Don't create the release in the GitHub UI or with `gh release create` first: once a release is published (and immutable releases are on), the zip can't be added to it, and the workflow stops with an error.

## Betas (early access)

A beta lets people try a change from an open pull request before it's released to everyone. Anyone who turns on beta versions for Contact Energy (**Pre-release** in the Marketplace, **Show beta versions** in HACS) is offered it; everyone else stays on the latest release.

Before tagging, check the branch doesn't change the workflows: a tag runs the release workflow as it is in the tagged commit, with permission to publish releases.

```bash
git fetch origin && git switch <pr-branch> && git pull
git diff --stat origin/main -- .github   # should print nothing; if not, review it first
git tag v2.3.0b1
git push origin v2.3.0b1
```

Use the version the change will be released as, with `b1`, `b2`, … for each new beta. The workflow builds it from the branch, once the branch's pull request checks have passed on that commit, and publishes it as a pre-release, never as the latest release. Ask people trying a beta to back up Home Assistant first: going back to the latest release means turning beta versions off and reinstalling, and a beta that changes how settings are stored may need the backup restored or settings re-entered afterwards.

Use a patch version (2.2.1) for fixes, a minor version (2.3.0) for new features or behaviour changes, and a major version for changes that need users to do something.

## Repository settings

These protect users' Contact Energy logins as much as the code, since everyone who installs a release runs it with their password. Check they're still on now and then:

- **Ruleset "main":** changes go through a pull request; Lint, Tests, Hassfest and HACS must pass; no deleting or force-pushing `main`. Admins can bypass.
- **Ruleset "release-tags":** `v*` and `V*` tags can't be created, moved or deleted except by admins, so a release always installs the code it was built from. That's why pushing a release tag reports "Bypassed rule violations": it's expected.
- **Immutable releases:** published releases and their zips can't be changed.
- **Private vulnerability reporting**, **Dependabot security updates**, **secret scanning with push protection** and **CodeQL default setup** are on (Settings → Security).
