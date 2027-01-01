[![License](https://img.shields.io/github/license/moralmunky/Home-Assistant-Mail-And-Packages)](https://github.com/moralmunky/Home-Assistant-Mail-And-Packages/blob/dev/LICENSE)
[![Latest stable release](https://img.shields.io/github/v/release/moralmunky/Home-Assistant-Mail-And-Packages?label=stable%20release)](https://github.com/moralmunky/Home-Assistant-Mail-And-Packages/releases/latest)
[![HACS Default](https://img.shields.io/badge/HACS-Default-orange.svg)](https://github.com/hacs/integration)
[![CI (dev)](https://github.com/moralmunky/Home-Assistant-Mail-And-Packages/actions/workflows/ci.yml/badge.svg?branch=dev)](https://github.com/moralmunky/Home-Assistant-Mail-And-Packages/actions/workflows/ci.yml?query=branch%3Adev)
[![Validation (dev)](https://github.com/moralmunky/Home-Assistant-Mail-And-Packages/actions/workflows/validation.yml/badge.svg?branch=dev)](https://github.com/moralmunky/Home-Assistant-Mail-And-Packages/actions/workflows/validation.yml?query=branch%3Adev)
[![Pre-commit (dev)](https://github.com/moralmunky/Home-Assistant-Mail-And-Packages/actions/workflows/pre-commit.yml/badge.svg?branch=dev)](https://github.com/moralmunky/Home-Assistant-Mail-And-Packages/actions/workflows/pre-commit.yml?query=branch%3Adev)
[![CodeQL (master)](https://github.com/moralmunky/Home-Assistant-Mail-And-Packages/actions/workflows/codeql-analysis.yml/badge.svg?branch=master)](https://github.com/moralmunky/Home-Assistant-Mail-And-Packages/actions/workflows/codeql-analysis.yml?query=branch%3Amaster)
[![Coverage (dev)](https://img.shields.io/codecov/c/github/moralmunky/Home-Assistant-Mail-And-Packages/dev)](https://app.codecov.io/gh/moralmunky/Home-Assistant-Mail-And-Packages/branch/dev)

[![GitHub contributors](https://img.shields.io/github/contributors/moralmunky/Home-Assistant-Mail-And-Packages)](https://github.com/moralmunky/Home-Assistant-Mail-And-Packages/graphs/contributors)
[![Commit activity (dev)](https://img.shields.io/github/commit-activity/y/moralmunky/Home-Assistant-Mail-And-Packages/dev?label=dev%20commit%20activity)](https://github.com/moralmunky/Home-Assistant-Mail-And-Packages/commits/dev)
[![Last commit (dev)](https://img.shields.io/github/last-commit/moralmunky/Home-Assistant-Mail-And-Packages/dev?label=dev%20last%20commit)](https://github.com/moralmunky/Home-Assistant-Mail-And-Packages/commits/dev)

## About Mail and Packages

The [Mail and Packages integration](https://github.com/moralmunky/Home-Assistant-Mail-And-Packages) connects to your email account and creates sensors tracking mail and packages scheduled for delivery **today**. It counts in-transit and delivered packages per shipper, generates a rotating GIF of USPS Informed Delivery mail images, and keeps everything completely local — no external services involved.

## Credits

Huge contributions from [@firstof9](https://github.com/firstof9) moving the project forward and keeping it active!

<a href="https://www.buymeacoffee.com/Moralmunky" target="_blank"><img src="/docs/coffee.png" alt="Buy Us A Coffee" height="51px" width="217px" /></a>

## Features

- Per-shipper sensors for packages in transit, delivered, and exceptions
- Delivery confirmation matching — Amazon attempted-delivery detection with order numbers, and exception sensors that expose their tracking numbers, so automations can match an attempt or exception to the delivery that resolves it (support varies by carrier; see the [support matrix](docs/architecture.md#9-delivery-confirmation-support-matrix))
- Marketplace carrier attribution *(in [PR #1579](https://github.com/moralmunky/Home-Assistant-Mail-And-Packages/pull/1579), open)* — DHL eCommerce shipments reported by eBay, Temu, or Shopify (including Shopify stores mailing from their own domains) will count under DHL, not the marketplace
- PledgeBox shipping updates — in-transit notices count under PledgeBox, shipments whose courier is 4PX count under the 4PX sensors instead, and a package reported by both PledgeBox and a carrier is counted once (carrier wins)
- USPS Informed Delivery — mail piece count and rotating GIF of today's mail images
- Camera entities per shipper with delivery images pulled directly from emails
- OAuth2 authentication support for Microsoft (Outlook/Exchange) and Google (Gmail)
- Email forwarding service support — match carrier emails via a forwarding header (e.g. SimpleLogin) or a per-carrier address list
- LLM vision grid image generation for use with AI-based automations
- All processing done locally on your Home Assistant instance — no data leaves your network

## How it works

From your Home Assistant instance, the integration connects via IMAP to the email account where your shipment notifications are sent. It checks the subject lines of today's emails from [supported shippers](https://github.com/moralmunky/Home-Assistant-Mail-And-Packages/wiki/Supported-Shipper-Requirements) against known delivery status language and counts matches. For USPS Informed Delivery emails it also downloads the mail piece images and combines them into a rotating GIF.

For Amazon, the configured marketplace domain selects its localized status subjects alongside the supported English subjects. For example, `amazon.de` supports both German and English notifications; choosing a marketplace does not restrict notifications to its local language.

See the [wiki](https://github.com/moralmunky/Home-Assistant-Mail-And-Packages/wiki) for full details.

> **Note:** The integration does not delete or modify your emails. Do not delete delivery emails on the day they arrive, as the integration needs to find them during its scans. You can filter shipping notifications into a dedicated folder and point the integration at that folder. Delivery images revert to the no-mail placeholder after the first scan past midnight, local time.

> **Privacy / Security:** All processing is done locally. No data is sent outside your Home Assistant instance. Files stored in the `www` folder are [publicly accessible](https://www.home-assistant.io/integrations/http/#hosting-files) by default — image filenames are randomised to reduce exposure. Two sensors are available for use in notifications:
> - `sensor.mail_image_system_path`
> - `sensor.mail_image_url` *(requires `External_URL` or `Internal_URL` to be set in HA general settings)*

## Installation

### HACS (recommended)

Mail and Packages is available in the [HACS](https://hacs.xyz) default store. Search for **Mail and Packages** and install from there.

### Manual

Copy the `custom_components/mail_and_packages` folder into your Home Assistant `custom_components` directory and restart.

## Support & Documentation

| Resource | Link |
|---|---|
| Configuration & email settings | [Wiki](https://github.com/moralmunky/Home-Assistant-Mail-And-Packages/wiki/Configuration-and-Email-Settings) |
| Supported shippers & requirements | [Wiki](https://github.com/moralmunky/Home-Assistant-Mail-And-Packages/wiki/Supported-Shipper-Requirements) |
| Troubleshooting | [Wiki](https://github.com/moralmunky/Home-Assistant-Mail-And-Packages/wiki/Troubleshooting) |
| USPS Informed Delivery image | [Wiki](https://github.com/moralmunky/Home-Assistant-Mail-And-Packages/wiki/USPS-Informed-Delivery-Image) |
| Text summary templates | [Wiki](https://github.com/moralmunky/Home-Assistant-Mail-And-Packages/wiki/Mail-Summary-Message) |
| Notification examples | [Wiki](https://github.com/moralmunky/Home-Assistant-Mail-And-Packages/wiki/Notifications) |
| Architecture & Design Standards | [docs/architecture.md](docs/architecture.md) |

## Contributing

Contributions are welcome. See [CONTRIBUTING.md](CONTRIBUTING.md) for guidelines and [DEVCONTAINER.md](DEVCONTAINER.md) for setting up a local development environment. All PRs and releases are based on the `dev` branch.

### Optional detailed package registry (test beta)

Enable local, persistent shipment records from existing carrier and merchant
notification emails. See [setup, privacy and validation](docs/package-registry.md).
Existing aggregate sensors continue to work unchanged.
