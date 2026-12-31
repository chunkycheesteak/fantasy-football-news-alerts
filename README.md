# Fantasy News Alerts

A Python app that turns NFL news alerts into fantasy football add/drop advice on your phone.

When an alert says a player is hurt, the app estimates how long he'll be out, works out which
teammates should get his work, and checks whether adding one of them would improve your lineup.

This is a personal learning project. The advice is an estimate, not a promise. I review every
suggestion and make any roster moves myself. The app does not make transactions.

## How it works

```mermaid
flowchart LR
    A[News alert on iPhone] --> B[Local server]
    B --> C[Claude reads the facts]
    C --> D[Expected absence]
    D --> E[Projections]
    E --> F[Share out the missing work]
    F --> G[Compare best lineups]
    G --> H[Claude writes a message]
    H --> I[Notification on phone]
```

| Step | File | What it does |
|---|---|---|
| Receive | `server.py` | Accepts alerts that include a secret, one at a time, and ignores duplicates |
| Read | `extract.py` | Claude pulls out the player, event and timeline, using only what the alert says |
| Team usage | `candidates.py` | Finds the player's team and how it uses each player |
| Absence | `absence.py` | Gives a chance of missing each game, from the rules in `seeds/absence_rules.csv` |
| Projections | `baseline.py` | Uses the latest saved FantasyPros snapshot, or its own averages |
| Missing work | `redistribute.py` | Shares his carries, targets and passes among teammates |
| Advice | `recommend.py`, `roster_moves.py` | Compares your best lineup before and after each move: YES, MAYBE or NO |
| Message | `message.py` | Claude writes a short message. If a check finds a wrong number or name, a template is used |
| Notify | `notify.py` | Sends the result to your phone with [ntfy](https://ntfy.sh). `notify_on` in `config.toml` picks which verdicts are sent |

Every run is saved in a table called `alerts_log`. The player data is stored in DuckDB and prepared
with dbt.

## Try a demo

Demo mode makes up news about a real player from an earlier week and runs every step after the
server. It then compares the advice with what really happened.

```powershell
.venv\Scripts\python.exe demo.py
.venv\Scripts\python.exe demo.py --player "Bijan Robinson" --event out_this_week --week 10
.venv\Scripts\python.exe demo.py --batch 20
```

| Option | What it does |
|---|---|
| `--seed N` | Repeats an earlier scenario |
| `--season`, `--week`, `--position`, `--player`, `--event` | Choose part of the scenario |
| `--include-on-roster` | Puts the news player on the demo roster |
| `--my-roster` | Uses copies of your own league files |
| `--reword` | Has Claude reword the made-up alert |
| `--notify` | Sends the result to your phone |
| `--batch N` | Runs N scenarios and prints a summary |

Example, shortened from `demo.py --seed 42`. The league and the news are made up:

```text
News:     Brock Purdy has been placed on injured reserve (before week 11)
Verdict:  YES: add Tyler Shough, move Brock Purdy to IR
Gain:     +13.1 points a week projected for weeks 11-16, +2.2 actual
```

## Set it up

You need Windows, Python 3.13, an [Anthropic API key](https://platform.claude.com/) and a
FantasyPros API key. Each alert or demo makes two small paid Claude calls.

1. Install the packages:

   ```powershell
   py -3.13 -m venv .venv
   .venv\Scripts\python.exe -m pip install -r requirements.txt
   ```

2. Copy the example files, then put your own details in the copies. Git ignores all four copies.

   ```powershell
   Copy-Item .env.example .env
   Copy-Item league_settings.example.yaml league_settings.yaml
   Copy-Item roster.example.csv roster.csv
   Copy-Item available_players.example.csv available_players.csv
   ```

3. Load the data, in this order. dbt needs at least one FantasyPros snapshot.

   ```powershell
   .venv\Scripts\python.exe load_data.py
   .venv\Scripts\python.exe fetch_fantasypros.py
   .venv\Scripts\dbt.exe build
   ```

4. Try one alert. This prints every step and doesn't send a notification.

   ```powershell
   .venv\Scripts\python.exe main.py test_cases\montgomery_alert.json
   ```

Scoring, verdict cutoffs and the demo league's size are in `config.toml`. Run `dbt build` again
after changing the scoring. During the season, run `load_data.py --refresh-2026`,
`fetch_fantasypros.py` and `dbt build` to update the data.

`available_players.csv` lists who is free in your league. The example has only a few players, so
replace them with your own. `refresh_league.py` can build this file and `roster.csv`, but it needs
league files saved by Claude through the FantasyPros connector.

## Get live alerts from an iPhone

1. Subscribe to your `NTFY_TOPIC` in the ntfy app. Anyone who knows the topic can read it, so make
   it long and random.
2. Start the server with `.venv\Scripts\python.exe server.py`. Only your own computer can reach it.
3. Install [Tailscale](https://tailscale.com/) on both devices, then let your phone reach the server:

   ```powershell
   & "C:\Program Files\Tailscale\tailscale.exe" serve --bg --http=8000 8000
   ```

4. In an iPhone Shortcut, add **Get Contents of URL**:
   - URL: `http://<your-computer>.<your-tailnet>.ts.net:8000/alert`
   - Method: POST
   - Header: `X-Alert-Secret`, with your `ALERT_SECRET`
   - JSON text fields: `title`, `subtitle` and `body`
5. Set the title to `FF TEST` and run the Shortcut. Your phone should show "Connection works".

The computer must be awake with the server running.

## Tests

```powershell
.venv\Scripts\python.exe -m unittest
```

Set up the league files and data first. These tests don't call Claude or send notifications.
`test_absence.py` is separate: run it by itself, and it makes one small Claude call per alert.

One test deletes all data from the demo week onward and checks that the advice stays the same. This
makes sure a demo never uses results from the future.

## Limits

- Demo news is made up, so the player usually kept playing and his teammates never got his work. A
  demo shows that the steps run, not how accurate the advice is.
- Projections built from a player's own averages can be out of date after an injury or role change.
- The chances of missing games are simple rules, not a trained model.
- Kickers and defenses are ignored.
- The seasons are set in `load_data.py`, for 2021 to 2026.

## Privacy

Keys, league files, downloaded data and logs are listed in `.gitignore`. The example files contain a
made-up league. Never commit `.env`.

## Credits

- Player stats, rosters, snap counts, depth charts and schedules: [nflverse](https://github.com/nflverse/nflverse-data)
- Player IDs: [DynastyProcess](https://github.com/dynastyprocess/data)
- Projections: [FantasyPros](https://www.fantasypros.com/). Its data isn't included here, and its
  terms apply to your own key.

This project isn't affiliated with the NFL, FantasyPros or any fantasy platform. It was built with
help from [Claude Code](https://claude.com/claude-code).

## License

The code is available under the [MIT License](LICENSE). The player data and projections it downloads
have their own terms.
