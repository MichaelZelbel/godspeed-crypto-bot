# Crypto Bot

> **Read this first.** Crypto Bot is free software that comes with no warranty. It promises no results, and no
> figure anywhere in this repository is a forecast. **You can lose everything you put into it.** It is not
> investment, tax or legal advice. Whether you may use Hyperliquid where you live is yours to check: its terms
> of use exclude people who live in the United States or Ontario (Canada) and residents or citizens of
> sanctioned countries. It starts in paper mode, with simulated money, and trades real money only after you have
> typed a confirmation yourself.

Crypto Bot is a trading bot for [Hyperliquid](https://hyperliquid.xyz), made as an add-on for your own
[Godspeed Mission Control](https://godspeedmissioncontrol.com) server (technical name `godspeed-crypto-bot`). It
decides once a day, checks your account every five minutes, tells you through your own Godspeed when something
needs you, shows its page behind your Godspeed sign-in, and keeps the renewal of its exchange key among your
Godspeed reminders. Nobody else holds your money or your keys. Crypto Bot takes no cut and charges nothing itself; Hyperliquid's own trading fees apply, and they are in the records.

## What it does

- **Three built-in strategies, you choose one** with the `strategy` setting:
  - `"trend"`: trend on BTC and ETH. It bets on the two coins rising or falling, depending on how they moved over
    the last one to four months, so it moves with the market.
  - `"carry"`: carry on BTC, ETH and SOL. It holds a coin and bets the same amount on its price falling, so price
    moves cancel out, and it collects the funding that bets on falling earn when most traders bet on rising.
  - `"mix"` (the default): half trend, half carry, set back to half and half every month.
  Risk limits, the cap, the guard and the live gate are the same for all three. Changing the setting takes effect
  at the next daily run, as a rebalance to the new targets. `status`, the page and the weekly report name the
  strategy in plain words.
- **Or your own strategy**, as a file of settings (`strategy = "file:<name>"`): which perpetuals, a signal from a
  fixed menu (momentum, moving-average cross, mean reversion, funding, fixed weights or an average of these), the
  direction, the sizing and how often it trades. `strategy check <file>` refuses anything outside the menu, one
  sentence per problem, or says in plain words what it understood. It is settings, never code. Your assistant can
  write it with you in your Godspeed's chat (see "Your own strategy" below). The format and three examples:
  [docs/strategy-files.md](docs/strategy-files.md).
- **A test against the past before it trades.** `backtest <strategy>` runs any strategy, built-in or file, day by
  day on Hyperliquid's past daily prices and funding with the same costs the bot's own records assume, and writes a
  report of its worst day, week and month, its deepest fall and how long it lasted, its fees and funding and how
  often it traded, beside simply holding the coins. It reads public data only and needs no key. Its first line says
  it: it is the past, not a forecast.
- **Paper first.** The installer starts in paper mode: the bot trades a pretend account against the live order
  book and books the real hourly funding, and nothing is signed or sent.
- **Real money only by your own typed sentence.** `go-live` prints one sentence (the network, your account, the
  bot's key, the most it may use and the strategy, with a short fingerprint of a strategy file); only you typing it, in
  a terminal, writes the confirmation file. Switching to another strategy, or changing the file, while trading real
  money needs a new sentence. The bot's
  key can place orders but can never withdraw or send money out of your account.
- **Safety checks.** A guard every five minutes, hard limits, a halt on a loss, a halt when the account
  stops matching the bot's books, a weekly check of Hyperliquid's terms. They limit risk; they do not remove it.

## Install

On a Linux server that runs Godspeed Mission Control, with systemd, as root. A Windows or Mac computer cannot run
it: the bot decides every day at 00:02 UTC and checks every five minutes, so it needs a server that stays on.

    curl -fsSL https://raw.githubusercontent.com/MichaelZelbel/godspeed-crypto-bot/v0.3.0/install.sh | bash -s -- --godspeed <your Godspeed Mission Control folder>

The Godspeed folder is the one that holds `.godspeed/`: `/opt/godspeed-mission-control` on a server set up with
Godspeed's one-line server installer, or the `godspeed` folder in the home of the account Godspeed's assistant runs as
on a Linux install of Godspeed itself. The line names the published release (`v0.3.0`), never the newest code. It asks once whether you live in the
United States or Ontario, or are a resident or citizen of a sanctioned country (your assistant can pass
`--restricted no`); if you do, it stops. Then it installs `uv` if it is missing, the program into
`/opt/godspeed-crypto-bot`, a system user, the timers and a configuration in **paper** mode (`network = "mainnet"`,
`strategy = "mix"`, 2,000 USDC of pretend money), checks itself, does one paper run and prints the page's address.
It makes no key and never switches to real money.

- It refuses, in one sentence and changing nothing: not Linux, no systemd, not root, no Godspeed at the folder, or a
  Godspeed older than 2.0.0-beta.6 (the first release with the deadline door on both server installs).
- **Running it again is the update**: the configuration, key, records, HALT file and page stay.
- **What changed in 0.3.0:** the ICT test (below): a second, separate book that trades one fixed ICT setup on BTC
  and ETH on 5-minute candles in the London and New York morning sessions, on paper or on Hyperliquid's practice
  exchange with play money, never with real money; `backtest ict` tests it against the past. It stays off until you
  run `godspeed-crypto-bot ict enable`; the daily strategies are unchanged.
- **What changed in 0.2.1:** in the chat, your assistant no longer puts borrowed money into a strategy file unless
  you ask for it, and it gives you the bot's reading of your strategy and the test's worst stretches in its last answer.
- **What changed in 0.2.0:** your own strategy, tested against the past and run on paper, also from your Godspeed's
  chat (below). The go-live sentence now names the strategy, so a bot that already trades real money pauses real money
  after this update until you type the new sentence (`godspeed-crypto-bot go-live`); the update says so.
- **What changed in 0.1.1:** on a native Godspeed server the bot no longer restarts Godspeed's web address.
- **Remove it:** `godspeed-crypto-bot uninstall` stops and removes the timers, command, page address, program, user
  and the recipe it gave Godspeed's assistant, and keeps the records and settings (and your strategy files in the
  mission control folder); `--purge` removes the records and settings too. It never touches the exchange: positions
  stay open unless you ran `flatten --yes` first (it refuses while the account holds positions, unless `--yes`), and
  the API wallet stays approved on Hyperliquid until you remove it there. A reminder to renew the key stays among your
  Godspeed reminders until you close it there; the uninstall says so when there is one.
- To install from your own checkout, add `--source <folder or .tar.gz>` (or set `CRYPTO_BOT_SOURCE`).

An assistant with a shell on the server can do all of it for you: [INSTALL-FOR-ASSISTANTS.md](INSTALL-FOR-ASSISTANTS.md)
holds its steps. The installer also puts a recipe (`skill/crypto-bot`) where Godspeed's assistant reads recipes, and a
`crypto-bot` folder in the mission control folder it works in, on a Godspeed installed on the server itself and on the
one-line Docker server alike. On the Docker server Godspeed's assistant lives in its container and cannot run commands
on the server, so for anything but your own strategy you run the commands there, or an assistant you use over SSH does.

## Your own strategy

**In the chat.** Tell your Godspeed's assistant the strategy you have in mind, in your own words. It asks what it needs
to know, writes it as a strategy file in `crypto-bot/strategies/` of your mission control folder, and says plainly
what the file cannot express instead of guessing. It then asks the bot, with a small request file in
`crypto-bot/requests/`, to check it (the bot says back in plain words what it understood), to test it against
Hyperliquid's past prices (it explains the worst day, week and month and the deepest fall from the report), and, once
you say yes, to run it on paper. The bot's relay answers each request within a minute (a first test can take a few
minutes while it fetches prices), beside the request. Nothing in that folder is ever run as a program, and only paper
actions go through it: real money, the cap, your account and the key are not reachable from the chat. Requests and
answers stay on the server (the folder's `.gitignore` keeps them out of git). Godspeed's own sync carries only its own
folders, so your strategy files stay on the server too, beside the bot's checked copy in
`/etc/godspeed-crypto-bot/strategies/`.

**In a terminal on the server.** `godspeed-crypto-bot strategy check <file>` says what the bot understood or every
problem; put the file in `/etc/godspeed-crypto-bot/strategies/<name>.toml`; `godspeed-crypto-bot backtest
file:<name>` tests it against the past; `godspeed-crypto-bot configure --strategy file:<name>` runs it from the next
daily run.

**Real money** with your own strategy is the same as with a built-in: you type the `go-live` sentence yourself, and it
names your strategy and the file's fingerprint. If you change the file, or switch strategy, real money pauses until you
type the new sentence.

## Going live

Real money is the last step, and the only one the bot cannot do for you. In order:

1. Deposit on Hyperliquid (your own step; the wallet address is the account).
2. `godspeed-crypto-bot configure --master <your address>` tells the bot which account is yours.
3. `godspeed-crypto-bot keygen --network mainnet` makes the bot's own key on this server and prints its address.
4. You approve that address as an API wallet on Hyperliquid's API page. It expires after at most 180 days; the bot
   keeps a reminder for the renewal among your Godspeed reminders.
5. You name the most the bot may use: `godspeed-crypto-bot configure --cap <USDC>` (there is no default for live).
   Then `godspeed-crypto-bot go-live`, typed by you in a terminal: it checks everything, prints the sentence (which
   names the strategy it will run), and switches on real money only when you type that sentence exactly. Input that
   is not a terminal is refused.
6. From the next daily run real orders are placed, with positions sized from the cap you named. `halt` stops the bot;
   `flatten --yes` tries to close everything (and says what it could not).

## The ICT test

A second, separate test that runs beside the daily strategy and never touches it. It looks for one trading setup on
Bitcoin and Ether, in the London and New York mornings: the market takes the previous day's high or low (the "sweep"),
turns and closes beyond a recent swing point (the "shift"), and leaves a gap between three candles. The test enters in
the middle of that gap, puts the stop just past the extreme of the move and the target twice as far away as the stop,
and closes whatever is still open at 16:00 New York time. Every minute it reads the 5-minute and 1-minute candles
and the order book from Hyperliquid's real market (always the real one, whatever network your daily book uses).

It is a test with practice money. On paper (the default) each fill is simulated against the real order book, with
Hyperliquid's taker fee, so the results already include what trading would have cost. It can also trade the same setup
on Hyperliquid's practice exchange (testnet), where its orders, fills and stops are real exchange events with play
USDC (see "On the practice exchange" below). Real money for it is not offered. It has its own
starting money (1,000 USDC unless you say otherwise), risks 1% of it on each trade, takes at most two trades per coin
a day and stops for the day after losing 2%. It halts itself, closes its trades and tells you once if it falls 25%
below its starting money, and tells you once if it fails 15 times in a row. Nothing else it does sends a message.
`halt` stops it with everything else, and `flatten --yes` closes its open trades too.

After a 25% halt it stays off until you run `ict enable` again, which gives it a new, written-down starting point
(the money it has then). Hyperliquid keeps only its latest 5,000 candles of each kind (about 17 days of 5-minute
candles, 3.5 days of 1-minute ones), so after a longer stop it walks the missed stretch over 5-minute candles,
assuming the worst (the stop first).

The past test is `backtest ict`: it runs the same rules over Hyperliquid's history on 5-minute candles (the rule the
test trades; Hyperliquid gives only about 17 days of them, so the main period is short and the archive grows with every
run of the test) and keeps the last 14 days apart. `--candles 15m` runs the earlier 15-minute rule over its longer
history, for comparison only.
`--start` and `--end` give both lengths the same days, and each report file carries its candle length in its name
(`ict-5m-...`, `ict-15m-...`), so the two never overwrite each other. A book that was started under the 15-minute rule
never trades what was decided before it first ran on 5-minute candles.

It is off until you switch it on (the installer installs its timer but never starts it, and an update leaves it as it
was). As root:

    godspeed-crypto-bot ict enable [--capital USDC]     # starts its timer: once a minute
    godspeed-crypto-bot ict disable                     # closes its open trades, stops the timer; its records stay

The settings are the `[ict]` table of the configuration (`enabled`, `mode`, `network`, `capital_usdc`, and
`master_address` if the practice account is not the configuration's own; see `deploy/config.example.toml`). Real money
for it is refused at three places: `mode = "live"` with `network = "mainnet"` says "Real money for the ICT test is not
offered in this version." when the settings are read, the ICT gate (below) refuses any network but testnet, and the
practice venue refuses to sign for anything but the practice exchange.

### On the practice exchange

`[ict] mode = "live"` (only with `network = "testnet"`) makes the ICT test send its orders to the practice exchange.
It still decides on real (mainnet) candles and books and sizes each trade by risk on the real prices; when it enters
or exits it sends an IOC order to the practice exchange's own book with the usual perp slippage limit, rounded to that
exchange's size rules and never under its minimum order. After an entry fills it places a reduce-only safety stop at
twice the stop distance from the practice fill (the net if the bot stops running) and cancels it when the bot closes the
trade. An entry the exchange rejects or does not fill is recorded with the exchange's reason, retried at most twice in
the same minute, then the trade counts as not entered. An exit that fails is retried every minute until the position is
flat (every exit is reduce-only, so it can never open or flip a position), with one alert after 15 minutes. Both results
are kept: the real-market result as on paper, and beside it the practice exchange's own fills, fees and funding, read back
from its records. The page, `status` and the weekly report show the real-market result first, with the sentence that the
practice exchange's prices drift from the real market.

Nothing signs until the ICT gate is open: the practice key (`keygen --network testnet`, approved for your account on the
practice site), the account address, and the ICT test's own confirmation file, `ICT-LIVE-CONFIRMED.testnet` beside the
daily one, which only `go-live --ict`, typed by you in a terminal, writes. The sentence names the ICT test, the practice
network, the account, the API wallet and the money:

    I approve practice trading by Crypto Bot's ICT test on testnet for the account <account> with the API wallet <wallet>, using at most <money> USDC of practice money.

It is refused while the daily book is live on the same network, because both would trade the same account's Bitcoin and
Ether. To switch it on, as root, in this order:

    godspeed-crypto-bot keygen --network testnet                       # prints the practice key's address; approve it for your account on the practice site
    godspeed-crypto-bot ict enable --mode live --network testnet --capital 1000 [--master <account>]
    godspeed-crypto-bot go-live --ict                                  # you, in a terminal: type the sentence
    godspeed-crypto-bot preflight --ict                                # ready: true; plain `preflight` lists what blocks the ICT test under "ict"

`selftest` has a step for it ("ICT safety stop rests, then is cancelled"): it opens the smallest BTC position, places a
far reduce-only stop, sees it resting, cancels it, sees it gone and closes the position again.

Where the results show: `status` has an `ict` block; the page has a section "ICT test" (open trades, the last 20
closed ones, wins and losses, the average result per trade in R, the net result, and the daily strategy's result over
the same days); the weekly report has the same numbers for the week and since the start, and from 30 closed trades it
asks the plain question whether the average result after costs is above zero. The records are in the same database
(tables `ict_trades`, `ict_state`, `ict_equity`), apart from the daily book's, and the 5-minute candles it read are
kept in `candles/` in the state folder.

## What the guard and the limits do

- **Cap:** the strategy trades with at most `capital_cap_usdc`; money above it is ignored. Per order at most 1.4
  times the cap, per day at most 4 times the cap of traded value. Every perpetual is set to 3x cross.
- **Halt on loss:** equity 25% below the starting capital halts, tries to close everything and tells you.
- **Guard (every five minutes):** compares what Hyperliquid holds with what the bot's books say it should hold (after
  a forced deleveraging it tries to restore the hedge, or sells the leftover; anything it cannot explain halts it),
  watches the price of the bridged tokens UBTC, UETH and USOL against their perpetuals (a gap stops new carry, a wide
  gap makes it try to close the pairs) and works to keep leverage and margin inside limits (it moves free cash, then
  shrinks carry pairs, and tells you when it cannot). Each of these can fail in a fast or thin market.
- **Terms check (weekly):** if Hyperliquid's terms of use change, new positions stop and you are sent the new
  clause to read; existing positions are kept.
- **Messages:** every halt the bot makes itself (a loss, a mismatch, an expired key) and every missed daily run is
  reported to you in one plain message through your Godspeed, when its channel works; a message waits and is retried
  until it does. A halt you ask for with `halt` is not announced.

## Commands

On the server everything goes through `/usr/local/sbin/godspeed-crypto-bot`:

    godspeed-crypto-bot status | report [--weekly] | preflight | test-alert
    godspeed-crypto-bot configure [--master ADDRESS] [--cap USDC] [--strategy mix|trend|carry|file:<name>]
    godspeed-crypto-bot strategy check <file> [--json]
    godspeed-crypto-bot backtest mix|trend|carry|file:<name> [--start YYYY-MM-DD] [--end YYYY-MM-DD] [--json]
    godspeed-crypto-bot keygen --network mainnet|testnet [--replace] | go-live | account-mode
    godspeed-crypto-bot halt [--reason R] | resume | flatten --yes [--reason R]
    godspeed-crypto-bot backtest ict [--candles 5m|15m] [--money USDC] [--start ...] [--end ...] [--json]
    godspeed-crypto-bot backtest trend-gate [--money USDC] [--start ...] [--end ...] [--json]   # the 28-day trend gate against holding, public data only
    godspeed-crypto-bot ict enable [--capital USDC] | ict disable | ict run
    godspeed-crypto-bot run-daily [--allow-late] | guard | check-deadline | terms-check | terms-accept
    godspeed-crypto-bot export [--start YYYY-MM-DD] [--end YYYY-MM-DD] [--out FILE]
    godspeed-crypto-bot page | relay | chat-door | eligibility --restricted yes|no | uninstall [--purge] [--yes]
    godspeed-crypto-bot --config <testnet config> selftest [--spot TOKEN]

## Records and the tax export

Everything is in SQLite at `/var/lib/godspeed-crypto-bot/bot.sqlite`: every run with its saved decision, every
order and attempt, fills with their slippage against the decision price, funding payments, equity per day, skipped
orders, guard actions, alerts, and the exchange's own fill and ledger records with their hashes.
`export` writes a tax-ready CSV of fills, fees, funding and transfers (UTC, the euro column blank).
`report` compares the account with the backtest's assumptions on the same days and splits any difference into
fills, fees, funding and orders that never happened. The page shows the account against its starting money, what it
holds, every trade (one sentence each), funding and fees per day, and what the safety checks did.

## Limits worth knowing

- Trading with real money can lose all of it. Paper trading does not remove the exchange's forced deleveraging, the
  bridge (2-of-3 MPC) behind the Unit tokens UBTC, UETH and USOL, failure of the exchange itself, or legal
  eligibility; the guard, the peg check and the terms check only limit them.
- Live trading is one cross-margin account with one position per coin. The guard works to keep perpetual leverage under 4x, and can fail to;
  the virtual books do not simulate isolated liquidations.
- Whether you may use Hyperliquid where you live is yours to check. The weekly terms check tells you when its list
  changes; it does not decide for you.
- A server is needed because the bot runs on a schedule. If the server is off at 00:02 UTC the day is skipped (a
  scheduled run starting after 06:00 UTC skips it) and you are told.
- Crypto Bot supports Hyperliquid only. See "Another exchange".

## Another exchange

The exchange is meant to be one replaceable part, and it is not fully that yet. The strategy
(`godspeed_crypto_bot/strategy.py`) is one pure function that knows no exchange, key or clock and never imports from
`venue/`. What talks to Hyperliquid (the API, instruments, signing, account modes, the public data the uninstall check
reads) lives in `godspeed_crypto_bot/venue/`, and the terms check in `godspeed_crypto_bot/terms.py`. A few other
places still name Hyperliquid: the way the bot builds its venue (`bot.py`), the settings for its tokens and networks
(`config.py`), the country question (`eligibility.py`), the safety checks that know the Unit tokens, the page text and
the self-test. So a second exchange is an addition that implements the interface in `venue/base.py`, its own terms
check and its own section in the assistant's instructions, and then widens those places. It is not only a new folder.

## How it works

**Strategy.** `strategy.py` holds `decide(history, books, equity)`. The trend book takes the average sign of
the 20, 60 and 120 day returns, sizes by 60 day volatility toward a volatility target with a covariance estimate,
with caps per coin and for the book, and a no-trade band. The carry book holds the Unit spot token long
and the perpetual short in equal quantity, enters when the trailing 7 day funding rate is above a threshold and exits
when it is below zero, resets both legs after a large price move and shares its equity between the active coins. In
the mix the two books are virtual, reset to half and half monthly, and netted per coin into one Hyperliquid position.
All inputs are Hyperliquid's own daily candles and hourly funding, through the 00:00 UTC close.

**Where the strategy comes from.** The arithmetic is vendored from the research that chose it, a long-history
hold-out test run separately (its engine is not part of this repository). `tests/fixtures/s3maj_holdout_parity.json.gz`
is that engine's own replay, and `tests/test_parity.py` feeds the same inputs to `decide` on every one of its
1,016 days and requires the same targets (bit for bit on the platform the fixture was made on, 1e-12 relative on
others), for the mix and for each single book. Nothing in it is a forecast of what the strategy will do from now on.

**The daily run** claims the day in SQLite (a finished day is never repeated; an interrupted one resumes with the
decision it saved). Every order is target minus what the account holds, read just before, so a rerun only does what
the first attempt did not. Perpetual orders are limit orders that fill immediately or cancel, at the mid price
moved by a small allowance; orders under $11 are skipped and recorded. A carry pair's two legs go to Hyperliquid
back to back, spot first; if a leg still fills under 90% after three attempts the bot tries to reverse the whole pair and you
are told.

**API wallet expiry.** The expiry is read from Hyperliquid each day. When a live key exists the bot keeps one
reminder in Godspeed's deadline list ("Renew Crypto Bot's exchange key before it expires"), and moving the key moves
its date. `preflight` refuses to go live with less than 14 days left. At expiry the bot halts and tells you.

**Messages.** The bot writes each message to an outbox; one root unit (`relay`, every minute) tells it on your
assistant's Telegram bot, the way Godspeed's other add-ons do, and keeps the reminder and the page's address. A
message waits and is retried until a channel takes it. Practice alerts (paper, dry-run, testnet) are marked as such.
When your Godspeed has no Telegram connected, the installer and `status` say so, and messages wait until it has.
`test-alert` queues one test message for your Godspeed's Telegram; check whether it arrives.

**Modes.** `dry-run` simulates every intended order at the mid price moved by the backtest's slippage model.
`paper` fills against the live order book and books the real funding. `live` signs with the bot's own key and
requires `mode = "live"`, the key, the account address, a cap you named, the country answer, and the confirmation
file for that network, whose text names the network, the account, the key and the cap. The bot never writes that
file. `network = "testnet"` runs the same code on Hyperliquid's practice exchange, where `selftest` proves
live signing, the order paths and, above all, that the bot's key cannot withdraw or send money: a withdrawal or send
is signed by the account's own key, and Hyperliquid attributes an API wallet's attempt to the API wallet's own empty
address, so the balance cannot move.

**Account modes.** The bot runs in either of Hyperliquid's two ordinary balance modes (unified account, or separate
spot and perpetual balances) and never changes the mode; `preflight` refuses anything else.

**The page** is one HTML file in plain words, written to `/var/lib/godspeed-crypto-bot-page/` and served behind your
Godspeed sign-in: on a native Godspeed server by one file in Caddy's add-on folder, on the one-line Docker server by a
small Caddy container of its own, on port 48445 of your Godspeed's address, or on the next free port when something
else on the server already uses 48445 (the Forge does, for one); the install says which port it took, and the page
keeps that port. If your hosting company has a firewall in front of the server, open that port there (48445 unless
the install named another), as you did for 80 and 443. It is never a public link: without your
Godspeed sign-in it sends you to Godspeed's own sign-in, and after signing in you open the page's address again. Its
times are UTC, with the server's own time zone beside them when that is not UTC (`timedatectl set-timezone` changes it).

**Where things live.** Code `/opt/godspeed-crypto-bot`; configuration `/etc/godspeed-crypto-bot/config.toml`; your strategy files
`/etc/godspeed-crypto-bot/strategies/`; state
`/var/lib/godspeed-crypto-bot`; logs `journalctl -u 'godspeed-crypto-bot-*'`. The names come from
`godspeed_crypto_bot/names.py` and one variable in the installer.

| When (UTC) | Unit | What |
|---|---|---|
| 00:02 daily | `godspeed-crypto-bot-daily` | read yesterday's close, decide, trade, record |
| every 5 min | `...-guard` | holdings, peg, drawdown, margin |
| 00:45 daily | `...-deadline` | tell you if the daily run did not finish; key expiry |
| Mon 01:00 | `...-report` | weekly comparison with the backtest's assumptions |
| Mon 06:00 | `...-terms` | whether Hyperliquid's terms of use changed |
| every minute | `...-relay` | root: messages, the key reminder, the page's address |

## For developers

`uv sync --locked`, `uv run pytest`, `uv run ruff check .`. The installer is tested end to end on a throwaway Linux
machine with systemd by `tests/test_install.sh` (see its header); the workflow `.github/workflows/install-scenario.yml` runs it
on a clean Ubuntu server every night and on demand, and opens an issue labelled `scenario-failure` when it fails. `tests/test_private_details.py` runs
`scripts/check-private-details.sh`, which fails on anything of a maintainer's own setup. Regenerating the parity
fixture needs the private research engine and is not part of normal development.

## Licence

MIT, see [LICENSE](LICENSE).
