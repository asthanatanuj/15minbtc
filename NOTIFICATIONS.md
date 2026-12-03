# PC and free phone alerts

In the running desk, press **Alerts** next to Dismiss. PC alerts are enabled by
default: a Windows notification, an app popup and three short sounds. Windows
notification settings, Focus/Do Not Disturb and volume still apply. Test PC is
clearly labelled and does not create a paper or real order.

Phone notifications use the free [Telegram Bot API](https://core.telegram.org/bots).
No paid notification subscription, broker password, public server or open PC port
is needed. The PC must keep running this app, stay awake, and have internet.

## Link your phone once

1. Install Telegram on your phone. Allow notifications and sound for your bot.
2. Open the verified **@BotFather**, send `/newbot`, and create a dedicated BTC15
   bot. It gives you a token. **Enter it in the app's masked Alerts field**, then
   press **Connect bot**. Do not paste it into an AI chat or browser address bar.
3. On your phone, open your new bot's username shown in Alerts. Send the exact
   `/start ...` pairing command from the app. Alternatively, Open bot opens a
   Telegram deep link; press Start there.
4. Press **Link & test phone** within ten minutes. It binds only a recent,
   matching pairing command in a private chat and sends a TEST message. Confirm
   you see it on your phone. Phone alerts are then enabled and saved.

You can mute either channel, turn PC sound off, test each channel, or unlink the
phone in Alerts. Changes to mute/sound checkboxes require **Save alert settings**.
The saved token is encrypted with Windows DPAPI for your current Windows user in
`data/notification_settings.json`. Keep the whole data folder private. If you
replace the PC/user account, pair again. Revoke a compromised token in BotFather.
An existing webhook/other update reader is not removed; use a dedicated bot.

## What triggers an alert

The first fresh qualifying Robinhood signal in each market: chosen-side model
probability at least the configured threshold (currently 80%) and actual chosen
RH ask strictly below the configured cap (currently 90 cents). The verified
contract must match ticker, target and window, and both the reference book and
RH quote must satisfy the existing five-second freshness check at dispatch.
Forecast entry validity is currently 20 seconds from the minute's data cutoff.
Expired, paused, unmatched and superseded signals are skipped.

An alert includes YES/NO, model probability, the **observed** RH ask and timestamp,
the current maximum budget, target, close, exact public contract link and forecast
expiry. Its price can change immediately: recheck the live ask, fees and contract
before purchasing. A model probability is an estimate, not a guarantee or a claim
of profitable trading. You make the real purchase manually inside Robinhood.

Alerts follow the main entry model, not the experimental ten-second display.
They are independent of paper balance and manual draft availability. The maximum
budget shown is your configured budget, not a claim of available real cash.
The once-per-market record survives app restarts in `data/notifications.sqlite3`.
Restarting or receiving another minute forecast does not send another blast for
an already claimed market. Enabling notifications does not replay old trades.

PC and Telegram deliveries use separate bounded background queues. Network work
does not block predictions. Uncertain/failed sends are recorded without automatic
retries, preventing duplicate or delayed trade prompts. Telegram acceptance
does not prove phone receipt. Delivery status appears in Alerts and the local log;
per-market receipts are saved in the notification database.

The app marks sent Telegram messages EXPIRED and removes their button when the
forecast expires or is superseded, on a best-effort basis while running. The
original expiry is always in the message because offline phones, closed apps or
network failures can prevent edits. An OS notification may retain the original
preview. Treat any expired alert as unusable; do not act on an old phone preview.
