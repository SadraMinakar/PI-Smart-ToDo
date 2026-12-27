# Smart To-Do

A self-hosted task dashboard for Raspberry Pi or a Linux PC. The app uses Flask and SQLite, serves its frontend locally, and can optionally open a short-lived public tunnel after an authorized email request.

## Features

- Add tasks, set importance and deadlines, organize tasks by category, and generate a daily task list.
- Keep ideas in their own tab and move them into other categories when ready.
- Mark tasks done or undone; undone items are excluded from daily completion totals and can be scheduled again.
- Search saved tasks and customize the names/colors of the original categories plus five extra slots.
- Use the calendar and monthly summaries to review progress.
- Optionally request a temporary `localhost.run` link by email. No tunnel opens until an authorized request is received; a session closes after 20 minutes by default.

The app creates a fresh `tasks.db` automatically the first time it starts. The current source tree contains no task database; runtime task data, category settings, and email credentials stay in local files.

## Linux PC setup

These commands are for Debian/Ubuntu-based systems. From a terminal:

```sh
sudo apt update
sudo apt install -y git python3 python3-venv python3-pip openssh-client
git clone https://github.com/SadraMinakar/PI-Smart-ToDo.git
cd PI-Smart-ToDo
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
./run-flask.sh
```

`run-flask.sh` is the simple Flask-only option: it starts neither the email watcher nor a tunnel. Keep the terminal open and press Ctrl+C to stop it; `python app.py` is equivalent. Open <http://127.0.0.1:5000>. Flask listens on the machine's network interfaces, so other devices on the same LAN may also reach port 5000. There is no app login; see [Security](#security) before sharing access.

### Optional: email-requested temporary tunnel on a PC

Set up Gmail first (instructions below), then from the project root run:

```sh
cp email_config.example.txt email_config.txt
nano email_config.txt
chmod 600 email_config.txt
./pc-setup/run-on-demand.sh
```

Replace the example email and password with your own values before starting. The script creates a private placeholder config and exits if you have not created one yet. It starts the app and mailbox watcher in the foreground; keep the terminal open. Press Ctrl+C to stop them. `APP_PYTHON=.venv/bin/python ./pc-setup/run-on-demand.sh` selects a virtual environment explicitly.

The optional localhost.run SSH diagnostic is in [`pc-setup/`](pc-setup/). It serves a disposable test page and does not use your task database or email config.

## Raspberry Pi setup

Use Raspberry Pi OS or another systemd-based Raspberry Pi Linux distribution with internet access. Clone this repository on the Pi, then run the installer from the repository directory:

```sh
sudo apt update
sudo apt install -y git python3
git clone https://github.com/SadraMinakar/PI-Smart-ToDo.git
cd PI-Smart-ToDo
sudo ./setup-on-demand-pi.sh
```

The installer is designed for a **fresh setup** and requires Python 3.9 or newer. It copies the app into `/root/smart-todo`, creates the `smart-todo.service` autostart unit, and initializes a blank `tasks.db` on first launch. It does not require an existing database or an old tunnel installation, and it never copies a database or real email credentials from the checkout. If needed, it installs `python3-flask` and `openssh-client` with apt. Existing files in the install directory are backed up before code updates; existing `tasks.db`, `categories.json`, and `email_config.txt` are preserved.

The installer creates `/root/smart-todo/email_config.txt` from the placeholder template if it does not exist. The app starts even before email is configured, but the tunnel watcher stays disabled while the file still contains placeholders. After completing the Gmail setup below, enable it:

```sh
sudo nano /root/smart-todo/email_config.txt
sudo chmod 600 /root/smart-todo/email_config.txt
sudo systemctl enable --now on-demand-tunnel.service
```

If the installer finds completed credentials, it enables the watcher automatically. Check services and logs with:

```sh
sudo systemctl status smart-todo.service
sudo systemctl status on-demand-tunnel.service
sudo journalctl -u on-demand-tunnel.service -f
```

Stop the services with `sudo systemctl disable --now on-demand-tunnel.service smart-todo.service`.

### Optional: Flask-only foreground run

If you want a manual Flask-only run instead of installing the systemd/on-demand setup, skip the installer and run this from the repository checkout. It starts no email watcher or tunnel:

```sh
sudo apt install -y python3-flask
./run-flask.sh
```

The Pi installer also copies the launcher to `/root/smart-todo/run-flask.sh`. If you use that installed copy, stop the systemd services first to avoid two processes competing for port 5000:

```sh
sudo systemctl stop on-demand-tunnel.service smart-todo.service
sudo /root/smart-todo/run-flask.sh
```

This runs in the foreground; press Ctrl+C to stop it. The app still has no login and is reachable from the LAN, so follow the [security guidance](#security).

An earlier version used an always-on `tunnel.service`. The fresh installer refuses to proceed if that service is active or enabled, and does not stop or disable it. Resolve any old service manually before setup; do not run two tunnel managers together.

## Gmail: send and receive setup

The email feature uses Gmail SMTP to **send** status/URL messages and Gmail IMAP to **receive** tunnel requests. The Pi or PC makes outbound connections only; no inbound mail server or router port-forwarding is needed.

1. Use a Gmail account for the app. Turn on Google 2-Step Verification, then create an **App Password** for this app. Use that App Password—not your normal Google password. Google may hide App Passwords for accounts managed by an organization or accounts without 2-Step Verification.
2. Enable IMAP for the mailbox in Gmail: **Settings → See all settings → Forwarding and POP/IMAP → Enable IMAP**, if that control is shown. Some accounts have IMAP enabled automatically or managed by an administrator.
3. Edit the private config file used by your installation:

   - **Linux PC:** from the repository root, run `cp email_config.example.txt email_config.txt`, `chmod 600 email_config.txt`, and `nano email_config.txt`.
   - **Raspberry Pi:** run `sudo nano /root/smart-todo/email_config.txt`, then `sudo chmod 600 /root/smart-todo/email_config.txt`. The Pi installer already creates this placeholder file.

   Set `EMAIL_ADDRESS` to the Gmail mailbox the app will use and `EMAIL_PASSWORD` to its App Password. Leave `REQUESTER_EMAIL` blank to send requests from that same Gmail account. If you send requests from a different address (for example, the mail app on your phone), put that exact sender address in `REQUESTER_EMAIL`.

4. Start the PC runner, or enable `on-demand-tunnel.service` on the Pi. The app sends a status email with a request button to the Gmail mailbox. The button creates an email **to `EMAIL_ADDRESS`**; send it from `EMAIL_ADDRESS` or the configured `REQUESTER_EMAIL`. The watcher checks the inbox about every 30 seconds and accepts only a new message with the expected sender, subject, and current one-time request token. It then opens the tunnel and emails the temporary URL.

Email transport details, if a network firewall is involved:

- Sending: Gmail SMTP over SSL, `smtp.gmail.com`, port `465`.
- Receiving: Gmail IMAP over SSL, `imap.gmail.com`, port `993`.
- Allow outbound connections to those hosts/ports and to the localhost.run SSH service. No inbound ports are required.

If no email arrives, check the spam folder, the App Password, IMAP setting, and that the watcher is running. On the Pi, inspect `sudo journalctl -u on-demand-tunnel.service -f`. If the request is ignored, use the newest status email and verify the message is sent from the configured `REQUESTER_EMAIL` to `EMAIL_ADDRESS`.

The watcher sends a status email when it first connects to the mailbox and after an IMAP outage is resolved. A requested tunnel also sends a new notification when SSH reconnects, even if the relay returns the same URL; the original 20-minute timer does not restart. The watcher retries failed notification emails while the event is still relevant. The journal (and `/tmp/tunnel.log` by default) logs mailbox outages/restoration, tunnel outages/restoration, and email attempts with the exception type and SMTP code when available; public URLs and account details are not logged. The mailbox and tunnel are separate: IMAP recovery does not imply that an SSH tunnel is online.

## Local data and credentials

- `tasks.db` is created automatically beside `app.py`. It is ignored by Git; back it up privately if you need to preserve your tasks.
- `categories.json` is created when you save category changes. It is ignored by Git.
- `email_config.txt` is local-only, ignored by Git, and should have mode `600`. The tracked `email_config.example.txt` contains placeholders only; copy it to create your private config.
- Do not commit task databases, app passwords, tunnel URLs, or backups. `.gitignore` protects future additions; it does not remove data that was committed in earlier Git history. Review/purge repository history before making an existing private repository public.

## Security

The web app has no authentication. The email sender/token check controls who can **open** the temporary tunnel; it does not protect the website once a public URL exists. Anyone who gets that URL can view and change tasks while the tunnel is active. The regular Flask server is also reachable from the LAN. Use private/disposable data for public-tunnel testing, restrict network access, and add authentication before using this for sensitive tasks or exposing it broadly. Revoke any App Password that is accidentally exposed.

## Tests

Run the Python test suite from the repository root:

```sh
python3 -m unittest discover -s tests -v
```

For the Flask API/frontend tests, install the project requirements first. Shell tunnel diagnostics require the corresponding client (`ssh` or `cloudflared`) and may connect to third-party tunnel providers; they are optional and are not part of the unit-test suite.
