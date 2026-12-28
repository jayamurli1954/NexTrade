# Options paper safety and capital estimates

The options lane uses read-only Angel One market data and simulated executions. It has no live-order entry point. The safeguards below are intended for paper testing before any separate live execution implementation is considered.

## Operating the paper lane

The Options Paper tab displays the safety state, alerts, positions, and the most recent broker margin snapshot. The configuration in `config/options_paper.json` currently uses a 20-second quote age, a 45-second outage limit, a 15-second REST request timeout, a 60-second heartbeat timeout, and a daily marked-loss limit of ₹5,000. These are configurable paper-trading thresholds. The daily loss calculation includes actual reconciled P&L booked on the current date and available marked P&L on open positions. The protective stop-limit buffer is 2% and the emergency exit cutoff is 15:20 IST.

If the data feed degrades, fresh entries pause. The outage limit counts only time in which an open option leg has no fresh price from REST or WebSocket; a missing index quote, a REST refusal covered by WebSocket prices, or a gap with no open position pauses entries without halting the day. A sustained outage, stalled heartbeat, daily loss breach, or incomplete protective exit halts the paper lane for the day and attempts to close open exposure as fresh prices become available. Current positions are matched against their simulated execution journal at startup. A quantity mismatch is quarantined for review, avoiding another simulated exit based on uncertain quantity. A partially filled exit retains the unfilled quantity, and a restart restores the same position.

Protective stop-limit orders are simulated, with slippage: when the price has gapped beyond the 2% limit, that leg is closed at the market price (journal event `protective_order_slipped`) and the other legs and strategies carry on. Only an exit that is rejected or partly filled halts the day. A separate local watchdog process detects a stopped heartbeat and records a durable emergency signal. The WebSocket market-data feed can supply contemporaneous option prices when REST access fails. WebSocket fallback fills use reported traded prices when bid/ask depth is unavailable, and that source is recorded in the journal.

The watchdog cannot obtain market prices or execute a simulated fill during a complete internet or host outage. It cannot deliver an alert while its host is powered off. Restarting an interrupted paper session uses its persistent state and safety halt. A live implementation requires validated broker-held protective orders, order-book and position reconciliation, independent remote monitoring, and a verified execution failover path.

The default strategies preserve their original entry structure for comparability. `require_defined_risk: true` rejects short entries without matching out-of-the-money long wings. Timed and positional straddles can select wings with the `wings` setting, while premium strangles use `hedge_premium`. The existing naked-strategy settings require a risk review before any live use.

## Alerts

Alerts are always written to the dated safety alert journal and shown in the Options Paper tab. To enable mobile delivery, configure an HTTPS webhook that accepts the JSON alert payload in the environment variable `NEXTRADE_OPTIONS_ALERT_WEBHOOK`, then restart the application. The webhook is optional, is never printed or persisted to the trading logs, and failures do not block paper risk processing. Verify delivery on the intended phone before relying on it.

## Margin estimates

The Options Paper tab shows an as-of timestamp, individual one-lot basket margins and a combined basket estimate from Angel One's read-only margin calculator. Portfolio offsets, prices, expiry, and broker policies can change the actual amount required. The snapshot is a capital-planning estimate, not an approval of a live trade or maximum loss. Refresh while the paper lane is stopped:

```powershell
python -m trading_app.options_paper.margin
```

## Failure testing

Run the isolated options tests using synthetic quotes and a simulated exit executor:

```powershell
python -m pytest tests/test_options_safety.py tests/test_options_paper.py tests/test_options_positional.py -q
```

The tests cover stale data, disconnected/rate-limited REST, a stuck request, streaming fallback, a halted process watchdog, restart, a rejected exit, partial fills, a stop-limit gap, reconciliation discrepancies, the daily loss limit, a failure near close, and the defined-risk entry gate. They do not place orders or require a broker login. The real paper ledger and report are outside the test output directories.

## Hedged evaluation profile

`config/options_paper_hedged.json` adds fixed-width protective wings to all six strategies and enforces the defined-risk entry gate. It has its own ledger directory, `logs/options_paper_hedged`, and leaves baseline paper positions and reports untouched. Three hedged strategies remained loss-making in the matched historical tests. The profile is for further paper evaluation only.

To select it in the dashboard, stop the current dashboard and launch from PowerShell:

```powershell
$env:NEXTRADE_OPTIONS_CONFIG = 'config/options_paper_hedged.json'
python launch_dashboard.py
```

The profile disables auto-start. Start the hedged paper lane explicitly in the Options Paper tab. To return to the baseline in a later session, close the dashboard, remove that environment variable and relaunch. Both profiles share a single process guard to prevent two options lanes and duplicate broker logins. The baseline and hedged reports use separate directories.

Refresh its margin snapshot while the paper lane is stopped with `python -m trading_app.options_paper.margin --config config/options_paper_hedged.json`.

## Resilience beyond the workstation

For live readiness, run the execution service independently of the desktop in an approved, dedicated cloud VM with a registered static public IP. Keep the desktop as a monitoring interface. Use a service manager to restart a failed worker, an independent remote heartbeat monitor and automated phone notifications, and a transactionally durable position/order journal stored outside the primary VM. A secondary host must remain fenced from order submission until the primary has been proven inactive and broker positions and working orders reconciled. Test failover with paper fills before registering any live credentials or enabling live orders.

For local recovery, use an appropriately sized UPS for the computer, fibre ONT/router and mobile backup connection; keep a separately connected broker mobile or web terminal ready for intervention. A broker-held accepted stop-limit order and protective wings offer protection during a local outage, but a stop-limit can remain unfilled if the market gaps. A cloud or backup host cannot guarantee fills through a broker or exchange outage. Confirm Angel One's current static-IP and client eligibility requirements before designing live failover: https://smartapi.angelone.in/exchange-regulations . NSE permits primary and secondary registered static IPs for connectivity redundancy: https://nsearchives.nseindia.com/content/circulars/INVG67858.pdf .
