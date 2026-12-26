# Chrono

> **Renamed:** this app was called **Talio Time** (Talio Time Interface) until v1.6.0. Computers running Talio Time
> update to Chrono by themselves; settings, scans, staff, licences and backups are kept. Downloads are now named
> `Chrono-<version>-…`; each release also carries the same app under the old `TalioTime-<version>-…` names, which is
> what an older Talio Time updater looks for.

Runs on a PC or server on the same network as your fingerprint / face scanners and keeps them in
sync with the Talio cloud (Supabase):

```
 Scanner ──(LAN)──▶ this computer ──(internet)──▶ Talio cloud
   scans  ─────────▶  saved locally  ────────────▶  device_punch → clock_event
   staff  ◀─────────  employee list  ◀────────────  employee
   fingerprints ────▶ backup  ───────────────────▶  biometric_template
```

If the internet is down, scans wait in the local database and go up at the next upload.
A web console on `http://127.0.0.1:8765` shows everything and lets you run jobs by hand.

## What each scanner brand supports

| | ZKTeco | Hikvision | Suprema | Anviz |
|---|---|---|---|---|
| How it connects | ZK protocol, port 4370 | ISAPI (HTTP), port 80 | BioStar 2 server API | TC_B protocol, port 5010 |
| Download attendance | ✓ | ✓ | ✓ | ✓ |
| Time sync | ✓ | ✓ | (BioStar syncs) | ✓ |
| Employees → scanner (add / rename / remove) | ✓ | ✓ | – | – |
| Fingerprint backup & copy to other scanners | ✓ | – | – | – |
| Face templates | stay on the scanner | stay on the scanner | – | – |
| Restart / clear data | ✓ | users only | – | – |

ZKTeco is the most complete because that is your SOHUAHIN scanner. Hikvision, Suprema and Anviz
are written from their public protocols and have not been tested on real hardware yet: run
`test-device` on them first.

## Setup

1. **Talio cloud** – apply `supabase/migrations/20261213120000_time_interface.sql` to the Talio
   Supabase project (SQL editor, or `supabase db push`). It adds the scanner tables, admin-only
   access rules and the trigger that turns scans into `clock_event` rows.
2. **Employee numbers** – the user ID on the scanner must equal `employee.employee_no` in Talio
   (for example `630119`). Scans from IDs Talio doesn't know are kept as *Not matched*; they are
   matched automatically as soon as the employee number is filled in. For IDs that can't match,
   add a row to `device_user_map`.
3. **Install** on the computer next to the scanners.

   **Mac app (easiest on a Mac):** download `Chrono-<version>-macOS-arm64.dmg` (Apple silicon, M1 and newer)
   or `-x86_64.dmg` (Intel) from the GitHub release, open it and drag **Chrono** to Applications.
   The first time, right-click the app → **Open** (it isn't signed by Apple yet; if macOS still blocks it,
   System Settings → Privacy & Security → **Open Anyway**). Chrono opens in its own window with a
   **setup wizard**: database key and hotel code — the letters set in Talio › Hotel Setup, e.g. `LPQPLP` (airport code + hotel; Check → Save), then your scanner (Test scanner, Check
   staff match, Save). Syncing runs in the background, so closing the window keeps it going; turn on
   **Start at login** in Schedule & settings → This app.

   **Windows app:** download `Chrono-<version>-Windows-x64.zip`, unzip it (for example to
   `C:\Program Files\Chrono`) and run **Chrono.exe**. If Windows SmartScreen warns, click
   **More info → Run anyway**. It opens in its own window with the same setup wizard as the Mac app.
   Syncing runs in the background after you close the window.
   For a server that must sync with nobody logged in, use the source install below instead
   (it runs as a Windows service-style task).

   **Linux server:** download `Chrono-<version>-Linux-x86_64.tar.gz`, unpack, copy
   `config.example.yaml` to `config.yaml`, then `./talio-interface -c config.yaml run`.

   **From source** (Python 3.10+):
   - Windows (as Administrator): `powershell -ExecutionPolicy Bypass -File install\windows\install.ps1`
   - Linux: `sudo bash install/linux/install.sh`
   - macOS: `bash install/macos/install.sh`
4. **Configure** – edit `config.yaml` (created from `config.example.yaml`): the Talio secret key
   (or set `TALIO_SUPABASE_KEY`), each scanner's IP, port and `hotel_id`, and the schedules.
5. **Check** before going live:
   ```
   .venv/bin/python -m talio_interface check                 # config + Talio connection
   .venv/bin/python -m talio_interface test-device sohuahin-1 # reads the scanner, changes nothing
   ```
   (On Windows use `.venv\Scripts\python.exe`.)

## Moving over from ZeeControl

Run both side by side for a few days, but **turn off "Delete TA after download" in ZeeControl**
first: otherwise ZeeControl may wipe scans before this software reads them. When Talio shows the
same punches as myHR, switch ZeeControl off.

## Jobs

| Job | Default | What it does |
|---|---|---|
| Attendance: scanner → computer | every 5 min | Pull new scans from every scanner |
| Attendance: computer → cloud | 06:10 09:10 11:10 15:10 18:10 23:10, and after each download | Send waiting scans to Talio |
| Employees from cloud | 02:00 | Download the staff list |
| Employees → scanners | 02:05 | Add new staff, update names; removing leavers is off by default |
| Scanner user list → cloud | 02:15 | Who is enrolled where, with fingerprint counts |
| Fingerprints & faces → cloud | 02:30 | Back up fingerprint templates |
| Fingerprints from cloud → scanners | off | Fill a new / replaced scanner without re-enrolling |
| Time sync | 23:00 | Set scanner clocks from this computer |
| Export attendance file | off | CSV per day (e.g. `D:/BackupTime/TA_131226.csv`) |
| Delete attendance on scanners | off | Uploads first, then clears only if every record is in Talio |

## Cluster: several hotels, several computers

- Install Chrono on **one computer per site** (or one computer for several hotels on the same network).
  All of them send to the same Talio database.
- **Hotel code (v1.3.0):** set each hotel's code in Talio › Hotel Setup › Hotel code (Chrono): the airport code (IATA) then the hotel part, e.g. `LPQPLP`.
  Chrono also still accepts the hotel's number.
- Each scanner has **its own hotel code**. Scans are matched only to employees of that hotel.
- **A new hotel joins the cluster:** nothing to install or update. Add the hotel in Talio and give it a code in
  Hotel Setup, then type that code in Chrono and click **Check → Save**. If a code isn't in the saved hotel list,
  Chrono reads the list from Talio again, so a hotel added a minute ago is found at once.
- **Shared cluster scanner:** in the scanner form, add the codes of other hotels whose staff also scan there
  (for example `1, 3`). Their staff are sent to the scanner and their scans are matched to them.
- **Same employee number in two hotels:** the scanner's own hotel wins. If neither hotel is the scanner's own,
  the scan is marked *Same number in 2 hotels* and is not guessed; fix the number in Talio and it is matched
  automatically.
- Each computer has its own installation ID. A scanner added on one computer can't be taken over by another;
  to move a scanner to a new computer, add it again there.
- New scanner IDs include the hotel code and a random part (e.g. `h4-main-entrance-3fa9c1`), so two hotels
  never share an ID.

## Safety notes

- **Wrong hotel protection:** each scanner gets a hotel or business code (Check → Save). *Check staff match*
  compares the scanner's users with that hotel's employees in Talio and suggests the best match. Until the
  hotel is confirmed, that scanner's scans stay on this computer and are not sent to Talio.
- **Wrong scanner protection:** the scanner's serial number is locked at setup. If a different scanner answers
  at the same IP address, syncing stops for it and an alert is sent.
- Changing a saved scanner's hotel needs the admin password (Schedule & settings → This app).

- `config.yaml` holds the Talio **secret key**: the installers restrict who can read it. Never
  put it on a shared drive or in Git.
- The console listens on 127.0.0.1 only. To open it to the network set `console.password`.
- Destructive scanner actions need the scanner's name typed to confirm.
- Fingerprint templates are biometric personal data: only Talio admins can read them (RLS).

## Building the apps

Publishing a GitHub release runs `.github/workflows/build.yml`, which builds every version on GitHub's
machines (Mac Apple silicon and Intel `.dmg`, Windows `.zip`, Linux `.tar.gz`, source `.zip`), runs the
tests and a start-up check on each, and attaches all the files to the release. You can also run it from the Actions tab, or locally on a Mac with
`bash packaging/macos/build.sh`. To remove the "unidentified developer" warning, add an Apple
Developer ID as repository secrets (`MACOS_SIGN_IDENTITY`, `APPLE_ID`, `APPLE_TEAM_ID`,
`APPLE_APP_PASSWORD`); the build then signs and notarises the app.

Keep the Mac awake (System Settings → Energy / Battery: prevent sleep when the display is off), otherwise
scans only sync while it is awake.

## Commands

```
python -m talio_interface run                     # service + console (what the installers start)
python -m talio_interface once download_attendance
python -m talio_interface test-device <id>
python -m talio_interface check
python -m pytest                                  # tests
```

Try it without a scanner: add a device with `brand: demo`.


## Staff in real time, backup folder, updates (v1.3.8+)

- **Staff from Talio every 5 minutes.** Chrono reads Talio's HR staff list every 5 minutes. When something
  changed (new person, new name, left), it sends the change to every scanner whose hotel is confirmed. A scanner
  that is off gets it at the next download.
- **Backup folder** (Schedule & settings → Backup folder; default `Documents/Chrono Backup`, or `Documents/Talio Time Backup` if that folder already exists):
  - `2026/12/TA_2026-12-19.csv`: every scan of that day, rewritten after each download (no duplicates);
  - `Database/talio-interface-2026-12-19.db`: a full copy of the local database every night at 01:30, kept 30 days;
  - `Logs/2026/12/upload_2026-12-19.csv`: one line for every scan sent to Talio; `activity_2026-12-19.txt`: every job result and error.
- **The app updates itself** (Mac and Windows apps). Every night at 03:40, or with **Update now**, Chrono
  checks the latest GitHub release, downloads the file for this computer, checks it against the release's
  `SHA256SUMS.txt` (and, on Mac, the app signature), sends any waiting scans, then swaps the app and restarts.
  The old app is put back if anything fails. Settings, scans and staff are not in the app, so they are kept.
  Linux servers update with `install/linux/install.sh`.

## Scans in Talio's timesheets (v1.4.1)

Every scan matched to a Talio staff member becomes a Talio clock-in / clock-out, the same record as a phone
clock-in, so Talio's timesheet screen shows it and works out hours, late and overtime itself:

- the first scan of the day is the clock-in and the last is the clock-out (Talio's own Clock import rule);
- a night shift that started at 14:00 or later keeps its after-midnight clock-out on the start day;
- a day HR typed in the timesheet always wins (Talio prefers HR's times);
- nothing changes in a month that is Approved, whose salary run is Paid, or that is locked for payroll;
- each scan in Chrono's Attendance page says what happened, e.g. "In Talio: clock-in 08:02 on 2026-12-19"
  or "Not added to the Talio timesheet: the 2026-11 timesheet is approved".

## Talio Support (v1.5.0)

**Talio Support** in the menu sends a ticket to Talio's developers: a `DEV-YYMMDD-XXXX` ticket, the same as one
opened in Talio › Talio Support, listed in its **All tickets**, e-mailed to support@talio.io (unless Mail Service ›
Email configuration has Talio Support e-mails off) and with the same answer-by time (Urgent 4 h, High 24 h, Medium 3
days, Low 7 days). A diagnostics file can go with it: version, scanners, job results and the recent log, never the
secret key, passwords or staff details. **My tickets** shows Talio Support's answers; a reply from here reopens a
resolved ticket. Tickets are kept under this computer's Talio install number, the one the Licensing Portal lists
(Settings › Licence, `talio_licence.py`).
