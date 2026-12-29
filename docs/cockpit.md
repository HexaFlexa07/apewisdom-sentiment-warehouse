# Pi-Cockpit

The code is in `cockpit/`, the Mac app in `mac_app/`.

The Pi-Cockpit is a small web app on the Pi, so that day-to-day checks need neither the Pi's IP address nor a terminal. It has three pages and nothing else: no SQL input, no shell, no file browser and no log viewer.
- **Status**: per collector job the latest run from `collector_run` (status, collection day, start, duration, rows, remark), with partial (`partial`) and failed (`failed`) runs highlighted, and a red "run ... missing" when a run the crontab (see [Automation](setup.md#4-automation-cronjob)) should have started is missing. A scheduled run counts as missing once its grace period has passed without a `collector_run` row of that job starting after the scheduled time (finra 02:20 + 90 min, prices 02:30 + 60 min, shares 02:40 until 07:00, apewisdom 16:00 and 18:00 + 45 min, borrow 16:05 and 21:45 + 60 min, hype_warning 16:15 and 18:15 + 60 min); a job that is running is never missing, and `edgar` has no fixed rhythm (it logs only when an index day is due), so it is shown but never reported missing. Below: all runs of the last 48 hours, the free disk space, the database size, CPU temperature, uptime and load, and the newest file in the backup folder (`BACKUP_DIR` or `~/backup`), red when last night's backup is missing (from 03:30) and marked when it nears Telegram's 50 MB upload limit.
- **Jobs**: one button per scheduled job, each with its fixed arguments: collectors/ApeWisdom.py, collectors/borrow.py `--slot 1605`, collectors/borrow.py `--slot 2145`, collectors/hype_warning.py, collectors/finra.py, collectors/market_data.py, collectors/shares.py and backup.py. There are no buttons for the backfills and a request carries nothing but the job's id. After a confirmation the job runs exactly like its cronjob (the venv's `python3`, or `/usr/bin/python3` for backup.py, the script started as a module, e.g. `-m collectors.borrow --slot 1605`, the project root as working directory and cron's environment; see [the commands of every job](setup.md#commands-of-every-job)) and its output appears in the app while it runs. A job that is already running, also one started by cron or from a terminal, is not started a second time (the process list is checked for the same script, started as a module or by its file name, with the same arguments; the two borrow slots are separate jobs). The output of the last 50 runs started from the app is kept in `cockpit_runs/` in the project folder (not in `cron.log`).
- **Database**: the tables with their row counts; any table page by page with sorting and a filter per column (text: contains; `=x` exact, `!=`, `>`, `>=`, `<`, `<=`, `a..b` range, `empty` / `!empty` for empty values; numbers as displayed, like `1,234.5`: a period is the decimal point, commas only separate thousands) and a CSV export of the filtered view (text cells starting with `=`, `+`, `-` or `@` get a leading `'` so spreadsheets do not run them as formulas). A ticker page shows the market and Reddit data stored for one ticker (not the hype warning tables): Reddit rank and mentions, prices, borrow fee and availability, FINRA short volume and short interest, share counts, splits and dividends and SEC EDGAR share counts, each with a link to the full, filterable table.

**Read-only by design.** The browser reads the database with its own account that may only `SELECT`. Table and column names are taken only from the live schema (unknown ones are rejected), all values are query parameters, every session is set to `READ ONLY`, and the app refuses to work with an account whose grants allow more than `SELECT` (for example root). Create the account once (MariaDB):
```sql
CREATE USER 'cockpit'@'localhost' IDENTIFIED BY 'your_cockpit_password';
GRANT SELECT ON apewisdom_database.* TO 'cockpit'@'localhost';
```
and add it to `.env`:
```text
RO_DB_USER="cockpit"
RO_DB_PASSWORD="your_cockpit_password"
```
Optional: `RO_DB_HOST` and `RO_DB_PORT` (default `localhost`, 3306). The cockpit does not use `DB_USER` / `DB_PASSWORD`; without `RO_DB_USER` the status page shows the system values only and the database pages show an error.

**Only on the tailnet.** The app listens on `127.0.0.1:8010` only; `tailscale serve` publishes it as HTTPS under the Pi's MagicDNS name to the devices of your tailnet (not to the internet, that would be `tailscale funnel`). Requests that start a job must come from the cockpit's own page (custom header and same origin). There is no login beyond that.

## Deploying the Pi-Cockpit on the Pi
The app needs no new packages (FastAPI, uvicorn, PyMySQL and python-dotenv are in `requirements.txt` already) and runs as its own service next to `api.py` (port 8000) and Grafana (port 3000), which stay as they are.
1. Update the project folder (e.g. `git pull` in `~/project`, the folder name the unit file expects) and create the read-only account and the `.env` entries above.
2. Install and start the service. `cockpit/cockpit@.service` is a template: the part after `@` is the user whose crontab runs the jobs (the app and the jobs it starts run as this user), and the project is expected in that user's `~/project` (if it lives elsewhere, adjust `WorkingDirectory` and `ExecStart` in the copied file). Replace `<user>` with that user name (`whoami` as that user prints it):
   ```bash
   sudo cp cockpit/cockpit@.service /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemctl enable --now cockpit@<user>
   systemctl status cockpit@<user>
   curl -s http://127.0.0.1:8010/api/ping     # {"app":"pi-cockpit"}
   ```
   `KillMode=process` in the unit keeps a job started from the app running when the service restarts.
3. In the Tailscale admin console, enable MagicDNS and HTTPS certificates (DNS page), once per tailnet.
4. Publish the app to the tailnet (persists across reboots):
   ```bash
   sudo tailscale serve --bg 8010
   tailscale serve status        # https://<pi-name>.<your-tailnet>.ts.net/ -> http://127.0.0.1:8010
   ```
   The cockpit is then at `https://<pi-name>.<your-tailnet>.ts.net/` from every device of the tailnet (the first call can take a few seconds while the certificate is issued).

After an update of the cockpit files: `sudo systemctl restart cockpit@<user>`. To remove it: `sudo tailscale serve --https=443 off`, `sudo systemctl disable --now cockpit@<user>`. An installation from before the folder layout (with `cockpit.py` in the project root) needs the steps in [updating-to-folders.md](updating-to-folders.md) once.

Starting it by hand for a test, from the project root: `venv/bin/python3 -m uvicorn cockpit.cockpit:app --host 127.0.0.1 --port 8010`.

## Mac App
`mac_app/` builds "Pi-Cockpit.app", which opens the cockpit with one click from the Dock:
1. On launch it switches Tailscale on with the Tailscale CLI (`/Applications/Tailscale.app/Contents/MacOS/Tailscale`, else `tailscale` from Homebrew; if the Tailscale app is not running, it is opened first). If Tailscale is not logged in, the window says so. The app runs the CLI with `TAILSCALE_BE_CLI=1`: the Mac App Store build of that binary acts as the CLI only when it sees a terminal or this variable, and started from the Dock it would otherwise try to start its GUI and fail ("The Tailscale GUI failed to start"). The Homebrew `tailscale` cannot talk to the App Store version's network extension, so with the App Store app installed the app's own binary is the one that works.
2. It waits until the cockpit answers (up to 45 seconds) and shows it in its own window. If the Pi cannot be reached, the window says so and offers "Try Again" and "Change Pi Address …". CSV exports are saved to the Downloads folder.
3. Closing the window quits the app. On quit it switches Tailscale off again, **but only if the app switched it on**; if Tailscale was already on at launch (for example for SSH to the Pi), it stays on.

At the first launch the app asks once for the Pi's machine name in Tailscale (as the Tailscale app shows it, not its IP address: the certificate of `tailscale serve` only covers that name, so an IP address is refused) and stores it; later launches start right away. The cockpit's address is then the HTTPS name of that tailnet device, looked up in `tailscale status`, so no tailnet name has to be entered. A full address (`https://…`) can be given instead. To change it later use "Change Pi Address …" in the app menu, or set it in a terminal:
```bash
defaults write local.apewisdom.pi-cockpit PiHostName <pi-name>                           # Tailscale machine name of the Pi
defaults write local.apewisdom.pi-cockpit CockpitURL https://<pi-name>.<tailnet>.ts.net/  # or a fixed address instead
defaults delete local.apewisdom.pi-cockpit                                               # forget it: asked again at the next launch
```

Build and install (needs only the Command Line Tools, `xcode-select --install`; no Xcode):
```bash
sh mac_app/build.sh                                 # -> mac_app/build/Pi-Cockpit.app
cp -R mac_app/build/Pi-Cockpit.app /Applications/
open /Applications/Pi-Cockpit.app                   # then right-click the Dock icon: Options > Keep in Dock
```
The app is signed ad hoc for this Mac; built locally, it opens without a Gatekeeper warning. The build output is not part of the repository.
