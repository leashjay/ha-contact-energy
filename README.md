<div align="center">

<img src="https://raw.githubusercontent.com/leashjay/ha-contact-energy/main/custom_components/contact_energy/brand/icon@2x.png" alt="Contact Energy for Home Assistant" width="120">

# Contact Energy for Home Assistant

**Your Contact Energy electricity and gas usage and cost, in the Energy Dashboard.**

[![CI](https://github.com/leashjay/ha-contact-energy/actions/workflows/ci.yml/badge.svg)](https://github.com/leashjay/ha-contact-energy/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/leashjay/ha-contact-energy)](https://github.com/leashjay/ha-contact-energy/releases/latest)
[![Home Assistant](https://img.shields.io/badge/Home%20Assistant-2026.5%2B-blue.svg)](https://www.home-assistant.io)
[![License: MIT](https://img.shields.io/github/license/leashjay/ha-contact-energy)](LICENSE)

[![Add integration](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=contact_energy)

</div>

> [!IMPORTANT]
> **Unofficial.** This integration isn't made, endorsed or supported by Contact Energy. It reads your usage from the web service the Contact Energy website uses, signed in with your own login, so Contact Energy could change that service and break this at any time. See [Your login](#your-login) for how your email and password are handled. "Contact Energy" is a trademark of Contact Energy Limited; the icon here is our own, not their logo.

Meets the Gold rules of Home Assistant's [Integration Quality Scale](https://developers.home-assistant.io/docs/core/integration-quality-scale/) (self-assessed, see [`quality_scale.yaml`](custom_components/contact_energy/quality_scale.yaml)).

**Contents:** [Features](#features) · [Install](#installation) · [Set up](#setup) · [Your login](#your-login) · [Energy Dashboard](#energy-dashboard) · [Examples](#examples) · [How it works](#how-it-works) · [Upgrading](#upgrading) · [Remove](#remove) · [Troubleshooting](#troubleshooting) · [Support](#support) · [Credits](#credits)

---

## Features

- ⚡ **Hourly electricity** usage (kWh) and cost (NZD), including off-peak and free-power hours
- 🔥 **Monthly gas** usage, with an optional price per kWh for cost (dual-fuel accounts)
- 📈 Feeds the **Energy Dashboard** directly, with no template sensors or YAML
- 🧾 **Rates and next bill** from your Contact bill: peak and off-peak rate, the rate right now, daily charge, next bill date and amount
- ⏪ **Loads up to a year of history** in the background
- 🔁 Keeps recent days up to date, signs in again when Contact's sign-in expires, and asks you to sign in again if your password changes
- 🛠️ A **Rebuild history** action that repairs negative bars and gaps left by older versions

## Requirements

- Home Assistant **2026.5** or later
- A Contact Energy account (electricity, and gas for dual-fuel accounts)

## Installation

### Via the Marketplace (recommended)

The Marketplace is built into Home Assistant **2026.11** and later, and replaces HACS. If you installed this through HACS, Home Assistant moved it across when you updated: there's nothing to do.

1. Go to **Settings → Marketplace** and accept the notice the first time.
2. Open the **⋮ menu → Add from link** and enter `https://github.com/leashjay/ha-contact-energy` (this needs a GitHub connection, which uses GitHub's device sign-in).
3. Select **Contact Energy**, then **Install**. The setup page opens straight away.

Updates appear under **Settings → Updates**, and a repair offers to restart Home Assistant when one needs it.

### Via HACS (Home Assistant before 2026.11)

1. Install [HACS](https://hacs.xyz/docs/use/download/download/) if you haven't already.
2. Go to **HACS → ⋮ → Custom repositories** and add `https://github.com/leashjay/ha-contact-energy` as an **Integration**.
3. Click **Download** on the **Contact Energy** card.
4. Restart Home Assistant.

### Manually

Download `contact_energy.zip` from the [latest release](https://github.com/leashjay/ha-contact-energy/releases/latest), unzip it into `/config/custom_components/contact_energy/`, and restart Home Assistant.

### Beta versions

Changes that need testing on real accounts are sometimes released as a beta first (versions like `2.3.0b1`). Betas are offered only if you opt in:

- **Marketplace:** Contact Energy has a **Pre-release** switch among its configuration entities (under **Settings → Devices & services → Marketplace**, on the Contact Energy entry). It's disabled until you enable it: enable it, then turn it on.
- **HACS:** **⋮ → Redownload**, turn on **Show beta versions**, and pick the beta.

**Back up Home Assistant before installing one.** Turning the option off again doesn't take you back: you stay on the beta until a newer release comes out. To go back sooner, reinstall the latest release (in HACS, **⋮ → Redownload** and pick it; otherwise [manually](#manually)), or restore the backup. A beta that changed how settings are stored may need the backup restored or settings entered again. Report anything odd on the beta's pull request or in an issue.

## Setup

Click **Add integration** above, or go to **Settings → Devices & services → Add integration** and search for **Contact Energy**.

| Option | Default | Notes |
| --- | --- | --- |
| Email address / Password | | The login you use for Contact Energy's website or app |
| Days of usage history | 90 | 1 to 365. The last 7 days load during setup; the rest loads in the background, with a progress notification. Days missed while Home Assistant was off also load in the background |
| Track gas usage | off | For dual-fuel accounts |
| Gas price per kWh | 0 | Optional. Contact reports no gas cost, so this is the only way to get one. Applies to all your gas usage until you add a price change (see below). `0` skips gas cost |
| Peak rate / Off-peak rate | empty | Only under **Configure → Settings**. Dollars per kWh (for example `0.30` for 30 cents), up to $2. They replace the rates read from your bill in the rate and **Current price** sensors. Leave empty to use the bill's |

Only one Contact Energy login can be set up. Everything except the login can be changed later under **Settings → Devices & services → Contact Energy → Configure**. Raising the days of history loads the extra days in the background.

To change the email address or password, use **⋮ → Reconfigure** on the same page. The new login must be for the same Contact Energy account; to switch accounts, remove the integration and set it up again.

## Your login

- **Where it's stored:** your email address and password are saved in Home Assistant's configuration storage (`/config/.storage`), in plain text, like every other integration's login. Anyone who can read your Home Assistant files or an unencrypted backup can read them, so keep backups encrypted (Home Assistant's default).
- **Where it's sent:** only to Contact Energy's API (`api.contact-digital-prod.net`), over HTTPS, to sign in.
- **What's never kept:** the integration doesn't log your email address, password, sign-in token or Contact's responses, and it doesn't fetch or store your address or other account details. From your account it keeps only the account and contract numbers and the business partner ID it needs to ask for usage and your bill, in memory.
- **Your bill:** it's read about once a day for the rate and bill sensors. Only the numbers and dates those sensors show are kept; your name, address and the rest of the bill aren't stored or logged.
- **If you change your Contact email address:** enter the new one under **⋮ → Reconfigure** (see [Setup](#setup)).
- **If you change your Contact password:** the next update is refused, the integration stops using the old password (so it can't lock your Contact account), and Home Assistant shows a notice asking you to sign in again. Enter your new password there; your history is kept.

More detail, and how to report a security problem, is in [SECURITY.md](SECURITY.md).

## Energy Dashboard

Go to **Settings → Dashboards → Energy → Configure** and add:

| Field | Value |
| --- | --- |
| Electricity consumed (grid) | **Electricity Usage**: total consumption, peak and off-peak |
| Cost | **Electricity Cost** (appears once data is available) |
| Gas consumed | **Gas Usage** (if gas tracking is on) |
| Gas cost | **Use a statistic** → **Gas Cost** (only if a gas price is set) |

> [!NOTE]
> **Data lags by about 2 days.** Today's and yesterday's usage won't appear yet. This comes from Contact Energy and is normal.

> [!WARNING]
> **Don't add "Special Rates" to the Energy Dashboard.** It shows how much of your usage was at a special, off-peak or free rate, and it's already *included in* Electricity Usage and Cost, so adding it would double-count.

<details>
<summary><b>Off-peak and free power: how they're counted</b></summary>

Hours in a genuinely free period add to **Electricity Usage** (kWh) but not to **Electricity Cost**. Hours at a cheaper off-peak *rate* are charged at that rate and included in Electricity Cost like any other usage. The cost is what Contact reports for each hour, not an estimate.

</details>

> [!WARNING]
> **Use the Electricity Cost statistic, not Current price, for electricity cost.** Electricity Cost is what Contact actually charged for each hour. The Energy Dashboard can instead work out cost from a price entity such as **Current price**, but that's an estimate (it relies on the off-peak hours being worked out correctly, and leaves out free hours and discounts). Never use both: picking Current price as well as the Electricity Cost statistic counts the cost twice.

<details>
<summary><b>Gas cost and price changes</b></summary>

Contact Energy doesn't report a gas cost, so the integration works it out as kWh × your price per kWh. It's an estimate: daily charges and discounts aren't included.

When your gas price changes, record it with the date it applies from: **Configure → Add a gas price change**. Each month is costed at the price in effect on its first day, so earlier months keep the price you paid then. **Remove a gas price change** undoes one, and the menu lists your prices. Months before your first price have no cost.

</details>

## Examples

Daily electricity use for the last 30 days, as a card (**Edit dashboard → Add card → Manual**):

```yaml
type: statistics-graph
title: Daily electricity
entities:
  - contact_energy:energy_consumption
stat_types:
  - change
period: day
chart_type: bar
days_to_show: 30
```

How much of it was at Special Rates (off-peak or free). Show it on a card like this rather than in the Energy Dashboard, where it would double-count:

```yaml
type: statistics-graph
title: Special Rates
entities:
  - contact_energy:free_energy_consumption
stat_types:
  - change
period: day
chart_type: bar
days_to_show: 30
```

The last two days stay empty until Contact publishes them. `period: day` groups hours into days in Home Assistant's time zone, not New Zealand days.

## How it works

- **Every 6 hours** the integration re-reads the **last 7 days**, because Contact's newest days are still being finalised. Gas, which Contact reports by month, is re-read for the last 24 months at the same time.
- **History** older than 7 days is loaded in the background after setup, and only if it isn't recorded yet, so restarting Home Assistant doesn't reload a year of usage. If your account is newer than the days of history you chose, it loads from the first day Contact has. If loading stops at a failed request, it starts again at the next update.
- **Missed days:** if a day can't be fetched, the update stops there and tries that day and the ones after it again at the next update. Nothing is skipped, so a day Contact can't supply holds up the days after it until it can (a repair under **Settings → Repairs** names the day). Days missed while Contact couldn't be reached, or while Home Assistant was off, are fetched in the background (up to 31 days per update), as far back as your days of history, so your totals don't get gaps or steps. If Contact is unreachable, an update gives up after a few failed requests.
- **Days are New Zealand days,** whatever time zone Home Assistant uses, because that's how Contact reports them.
- **Signing in:** Contact's sign-in expires after a few hours, so the integration signs in again once its sign-in is 30 minutes old, and once more if Contact returns a server error. If Contact can't be reached when Home Assistant starts, Home Assistant retries setup later. If Contact answers but the login has no account with a contract, setup stops with an error rather than retrying.
- **Fewer requests:** usage is asked for several days at a time (7 for the regular update, up to 31 when loading history). Contact has been seen answering only the first day of a range, so any day that comes back empty is checked on its own; if Contact isn't answering ranges properly, the integration goes back to one request per day until Home Assistant restarts. If a range request fails, the rest of that update asks for one day at a time and the next update tries a range again.
- **Where the numbers go:** into Home Assistant's **long-term statistics**, not into sensors. The **Contact Energy Usage** and **Contact Energy Gas usage** entities are hidden diagnostic entities on a **Contact Energy** service device, and always read `0`: they only exist so the integration has entities. New installs add them disabled; you can enable them on the device page, but updates don't depend on them. The gas one is removed when gas tracking is turned off. To see your data, use the [Energy Dashboard](#energy-dashboard) or **Developer tools → Statistics**. Disabling these entities doesn't stop updates; to stop the integration, disable or remove it (see [Remove](#remove)).
- Each update carries on from the totals already stored, so re-reading recent days never makes earlier history jump or go negative. It rewrites every hour it re-reads, including hours with no usage, so no out-of-date total is left behind. If Contact returns nothing at all for a day, that day keeps the usage already recorded for it rather than being wiped, and so do the hours Contact hasn't published yet.
- **Problems** that hold up loading history, such as a day Contact can't supply, show under **Settings → Repairs** until they clear.
- **Logging:** if Contact becomes unavailable, the log says so once, and once more when it's back, rather than at every update. For the details of each request (status codes, dates and error types; never your login, account numbers or usage), turn on **Settings → Devices & services → Contact Energy → ⋮ → Enable debug logging**, and turn it off again afterwards.

### Rebuild history

Use this if the Energy Dashboard shows negative bars, or days with no usage that should have some. Older versions could leave these in your history, and regular updates don't go back far enough to fix them.

1. Work out how many days to rebuild: count the days from today back to the oldest negative bar or gap, and add a few. For example, if the first bad day is 3 May and today is 30 November, that's 211 days, so use 215. The most is 365, and asking for more days than Contact has usage for does no harm.
2. Go to **Developer tools → Actions** and choose **Contact Energy: Rebuild history**. Only an administrator can run it.
3. Turn on **Days** and enter that number. If you leave it off, the action uses your **Days of usage history**, which may not reach far enough back; the notification at the end says so if older history wasn't rebuilt.
4. Select **Perform action**.

The integration fetches each of those days from Contact again and rewrites every hour of electricity usage, cost and Special Rates, carrying on from the total before the first day, so the totals run on without steps or gaps. A day Contact returns nothing for keeps the usage already recorded for it, and so do the hours after the last one Contact has, so the totals join up with them. Drops in that recorded usage are left out, and so are jumps bigger than any real hour (more than three times Contact's largest hour in the same run, and at least 10 kWh), which older versions could leave after a drop. The first hour of each such stretch may count as none. The notification lists the days kept and how many hours were left out, so you can check those days in the Energy Dashboard.

It asks Contact for up to 31 days per request (one day per request if Contact isn't answering ranges properly), so even a year takes at most a few minutes. It runs in the background: a notification shows progress and, at the end, says which days were rebuilt. If a day can't be fetched or Contact refuses the password, nothing is changed and the notification says why (naming the day, if a day failed), so you can run it again later. Days before your account started are skipped: if the first few fail, it looks for the first day Contact has and rebuilds from there.

Gas isn't rebuilt: every update already rewrites the last 24 months of gas.

### Sensors

The **Contact Energy** device has these sensors. The ones marked *bill* are read from your bill and haven't been confirmed on every plan yet: please open an issue if one looks wrong.

| Sensor | Shows |
| --- | --- |
| Peak rate | Your peak (or only) rate, in dollars per kWh (*bill*). Its `source` attribute says `bill` or `override` |
| Off-peak rate | Your off-peak rate, in dollars per kWh (*bill*), with `source` like Peak rate |
| Current price | The rate for the hour now: the off-peak rate in your off-peak hours, otherwise the peak rate. Updated on the hour |
| Daily charge | Your daily (fixed) charge, in dollars per day (*bill*) |
| Next bill date | When your next bill is due (*bill*) |
| Next bill amount | The bill amount (*bill*) |
| History stored | Diagnostic: how many days with electricity usage are recorded, over the last 395 days |

**Off-peak hours** aren't on the bill, so they're worked out from your last 14 days of usage: an hour of the day counts as off-peak if every time you used power in that hour, all of it was charged off-peak. Plans whose off-peak hours change from day to day (for example all day at weekends) therefore show those hours as peak.

The bill is read about once a day. If it can't be read, the sensors keep their last values; they stay available while the usage update is failing, as long as they have a value.

## Upgrading

<details>
<summary><b>To 2.3.0</b></summary>

Your gas price moves into the new gas price schedule automatically, as one price applying from the start, so past months are costed as before. Add a gas price change in **Configure** when your price changes.

Going back to 2.2.0 isn't clean. 2.2.0 doesn't read the schedule, so gas cost stops being written until you open **Configure** and enter your gas price again, and any dated price changes are lost (2.2.0 only knows a single price). If you then upgrade again, the single price becomes a schedule from the start again and you need to re-add your price changes. To return to exactly where you were, restore a Home Assistant backup made before upgrading.

</details>

<details>
<summary><b>To 2.2.0</b></summary>

Nothing to do. On the first start:

- The integration's entities move to new internal IDs that don't contain your email address. Their names, entity IDs and history stay the same.
- If the integration's title in **Devices & services** was your email address, it becomes "Contact Energy".
- History you already have isn't reloaded.

If you somehow have more than one Contact Energy entry, the log warns about it: they all write the same statistics, so delete all but one.

</details>

<details>
<summary><b>From 2.0.1 or earlier</b></summary>

Older versions left any hour with an off-peak or free rate out of "Contact Energy" (now **Electricity Usage**) and its cost, so totals were too low. Now every kWh counts. The statistic IDs are unchanged, so your Energy Dashboard keeps working, but only days that get re-read are corrected.

**To fix older history too:** open **Configure** and raise **Days of usage history** (up to 365). Then compare a day with the Contact Energy website to check it matches.

Older versions also had a "Contact Energy Usage" sensor with a `total` state class, which produced meaningless zero statistics. You may see a "no longer provided" fix under **Developer tools → Statistics**; it's safe to delete those entries.

</details>

## Remove

1. Go to **Settings → Devices & services → Contact Energy**, open the **⋮ menu** and select **Delete**. This stops all requests to Contact Energy and deletes the saved email address and password. To stop it for a while instead, select **Disable**; nothing runs until you enable it again.
2. Your usage history stays in Home Assistant's long-term statistics, so past days stay in the Energy Dashboard. To stop showing it, remove the Contact Energy sources from **Settings → Dashboards → Energy**. The `contact_energy:` statistics themselves stay in Home Assistant's database: Home Assistant only offers to delete statistics it reports a problem with under **Developer tools → Statistics**.
3. To remove the code, uninstall **Contact Energy** under **Settings → Marketplace** (or in HACS), or delete `/config/custom_components/contact_energy/` if you installed it manually, then restart Home Assistant.

## Troubleshooting

| Symptom | Cause and fix |
| --- | --- |
| The **Contact Energy Usage** entity shows `0`, or is hidden or disabled | Expected: the data is in statistics, not in the entity. See [How it works](#how-it-works) |
| No data for today or yesterday | Contact Energy publishes about 2 days late |
| "Invalid email address or password." | Check you can sign in at myaccount.contact.co.nz with the same details |
| "Contact Energy couldn't be reached or is having problems. Try again later." | Contact's API is down or answered unexpectedly. Try again later; if it keeps happening, open an issue |
| "Signed in, but no Contact Energy account with a contract was found on this login." | The login has no account with a contract, for example a closed account. Setup stops rather than retrying: once the account is sorted, select **⋮ → Reload** on the integration |
| "Contact Energy is already set up. Only one Contact Energy login is supported." | To change the email address or password, use **⋮ → Reconfigure**. To switch to another Contact account, remove the existing entry first |
| "Contact Energy hasn't signed in since it was updated, so it can't check the new login is for the same account." | Reconfigure needs one successful update first. Sign in again if asked, or wait for the integration to load, then try again |
| "That login is for a different Contact Energy account." | Reconfigure only changes the login for the same account. Remove the integration and set it up again to switch accounts |
| A notice asks you to sign in to Contact Energy again | Contact refused the saved password, usually because it changed. Enter the current password; history is kept |
| Log shows "Failed to fetch … usage … HTTP 502" on every update and no new data (2.1.2 or earlier) | Those versions never signed in again after Contact's sign-in expired. Update |
| Gas shows no data | Turn on **Track gas usage** in **Configure**. See the gas limitation below if it's still empty |
| A rate, Current price or a bill sensor shows `unknown` | The bill couldn't be read, or its charges were ambiguous (for example two different peak prices, or a price that doesn't look like dollars or cents per kWh), so the integration doesn't guess. Set **Peak rate** / **Off-peak rate** in **Configure**, and please open an issue (without your bill) so the parsing can be fixed |
| Older days look too low after upgrading from 2.0.1 or earlier | Raise **Days of usage history** in **Configure** (see [Upgrading](#upgrading)) |
| Negative bars, or missing days, in the Energy Dashboard | Usually history written by an older version. Run [Rebuild history](#rebuild-history) with enough days to reach the oldest one |
| A repair says "Contact Energy usage for *a date* can't be loaded" | Contact didn't supply that day, so the days after it are waiting (nothing is skipped). It's tried again at the next update or restart, and the repair goes once the day loads. If it stays for a few days, check that day on Contact's website and open an issue |
| You need more detail about a problem | Turn on debug logging (see [How it works](#how-it-works)), wait for the next update or reload the integration, then download the log from the same menu when you turn it off. Check it for anything personal before sharing it |
| You're asked for diagnostics | **Settings → Devices & services → Contact Energy → ⋮ → Download diagnostics**. It has your options and how updates are going (whether the last one worked and the type of error, the day holding up history, the last day with usage). Your email address and password are redacted, and it never includes your sign-in token, account or contract numbers, or Contact's responses |
| "Contact Energy is already loading or rebuilding usage history" | History is still loading or a rebuild is running. Wait for its notification to say it's finished, then try again |

### Known limitations

- **Gas detection is a best guess.** Contact's API doesn't say which contract is gas. The integration treats the contract that returns hourly usage as electricity and the other as gas; if it can't tell, it uses the order Contact lists them in. If your second contract is something else (for example a second meter), gas tracking may stay empty. Please open an issue if you hit this.
- **One login, one account:** one Contact Energy login per Home Assistant, and the first account on that login.
- **Gas is monthly.** The Energy Dashboard shows each month's gas as one bar at the start of the month.

## Roadmap

- [x] Rates, current price and next bill details from your Contact bill
- [x] Fewer requests to Contact when loading history
- [ ] Solar / feed-in (exported energy) tracking
- [ ] Multi-account support

## Support

This integration is maintained in spare time. Issues and pull requests are read in periodic batches rather than day to day, so a reply can take a few weeks; security reports are looked at first. Please use the [issue templates](https://github.com/leashjay/ha-contact-energy/issues/new/choose) and check [Troubleshooting](#troubleshooting) first.

## Contributing

Pull requests are welcome: see [CONTRIBUTING.md](CONTRIBUTING.md).

<details>
<summary><b>Development</b></summary>

The code targets Python 3.14, as Home Assistant does. Opening this repo in VS Code with the [Dev Containers extension](https://marketplace.visualstudio.com/items?itemName=ms-vscode-remote.remote-containers) sets up a local Home Assistant (dependencies come from `scripts/setup`). Then:

```bash
bash scripts/develop     # start Home Assistant at http://localhost:8123, then add the integration in its UI
bash scripts/lint        # Ruff: lint fixes and formatting
python -m pytest tests/  # tests, run against a real Home Assistant
```

Without the dev container, create a virtual environment first:

```bash
python3 -m venv .venv && source .venv/bin/activate
bash scripts/setup       # pip install -r requirements.txt
```

The tests use [`pytest-homeassistant-custom-component`](https://github.com/MatthewFlamm/pytest-homeassistant-custom-component), so they run against a real Home Assistant, and they can't reach Contact Energy.

#### Scripts that call Contact's API directly

`scripts/probe_api.py` (checks which fields Contact returns) and `scripts/capture_usage_fixtures.py` (saves real usage responses to `raw_data/usage/` for writing tests) read your login from `.env` (copy `.env.example`). They print status codes, field names and sample usage values, never your login, account numbers or address. `raw_data/` and `.env` are gitignored because they hold your login and real usage data: never commit or share them, and redact anything you copy into `tests/`.

</details>

## Credits

| | |
| --- | --- |
| [@codyc1515](https://github.com/codyc1515) | Wrote the original [ha-contact-energy](https://github.com/codyc1515/ha-contact-energy), which this is a fork of |
| [@aquaosrs](https://github.com/aquaosrs) | Early fixes that got the original sensor working |
| [@njs50](https://github.com/njs50) | Gas tracking and the history backfill |
| [@ChipwizBen](https://github.com/ChipwizBen) | Electricity contract detection, and signing in again when Contact's sign-in expires |

Maintained by [@leashjay](https://github.com/leashjay). Thanks also to everyone who has reported issues. Licensed under the [MIT License](LICENSE).
