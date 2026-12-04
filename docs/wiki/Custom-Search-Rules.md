# Custom Search Rules

If your carrier sends delivery notifications in a language, format, or from a sender address that isn't built into Mail and Packages yet, you can add your own **sender email addresses**, **subject lines**, and **body search terms** directly in the Home Assistant UI — without waiting for a new release.

## How It Works

- **Additive merging:** Custom rules are **added on top of** the integration's built-in defaults. You won't break existing detection, and you will still receive new built-in rules when you update the integration.
- **Per-sensor:** Rules are configured individually for each sensor (e.g., `Mail UPS Delivering`, `Mail UPS Delivered`).
- **Revert to defaults:** Removing all custom entries for a sensor and clicking **Submit** reverts that sensor back to its built-in defaults.

---

## How to Configure

1. Go to **Settings → Devices & Services → Mail and Packages**.
2. Click the **Configure** (gear) icon on your entry.
3. Choose **Custom search rules** from the menu:

   ![Mail and Packages Options menu](https://github.com/moralmunky/Home-Assistant-Mail-And-Packages/raw/master/docs/custom_search_rules_menu.png)

4. Select the **Sensor** you want to customize (sensors that already have custom rules are labeled `(customized)`) and click **Submit**:

   ![Custom Search Rules sensor selector](https://github.com/moralmunky/Home-Assistant-Mail-And-Packages/raw/master/docs/custom_search_rules_sensor.png)

5. On the next screen, review the sensor's built-in defaults shown at the top, then click **+ Add** under any field you want to extend:
   - **Additional sender email addresses** — e.g. `notifications@carrier.example`
   - **Additional subject lines** — e.g. `UPS-update: pakket is gepland voor bezorging vandaag`
   - **Additional body search terms (supports regex)** — e.g. `out for delivery` or `delivered\s+today`

   ![Custom Search Rules editor](https://github.com/moralmunky/Home-Assistant-Mail-And-Packages/raw/master/docs/custom_search_rules_edit.png)

6. Click **Submit** to save your changes.

---

## Examples

### 1. Adding a Localized Subject Line

Suppose UPS in your region sends out-for-delivery emails with a Dutch subject that isn't matched yet:

- **Sensor:** `Mail UPS Delivering`
- **Additional subject lines:** `UPS-update: pakket is gepland voor bezorging vandaag`
- Leave **Additional sender email addresses** and **Additional body search terms** blank (the built-in UPS sender addresses `mcinfo@ups.com` and `pkginfo@ups.com` will still be used).

### 2. Adding an Alternate Sender Email Address

If a carrier starts sending notifications from a new regional address:

- **Sensor:** `Mail DHL Delivered`
- **Additional sender email addresses:** `noreply@dhl.example`

### 3. Adding a Body Search Term or Regex

Some carriers reuse the same subject line for multiple statuses and only distinguish them in the email body:

- **Sensor:** `Mail FedEx Delivering`
- **Additional body search terms (supports regex):** `scheduled for delivery today`
- Or using a regular expression: `out for delivery|arriving today`

> **Tip:** Body search terms are validated as regular expressions when you click **Submit**. If you see an invalid regular expression error, check for unescaped special characters like `[`, `(`, or `\`.

---

## Troubleshooting

- **Rule not matching?** Enable debug logging for `custom_components.mail_and_packages` in Home Assistant to see the exact IMAP searches and matched headers/subjects.
- **Found a missing carrier rule that would help others?** Please consider opening an issue or pull request on [GitHub](https://github.com/moralmunky/Home-Assistant-Mail-And-Packages/issues) with the sender address and subject line so it can be added to the built-in defaults for everyone.
