# PACS Admin Tool

A portable, self-contained DICOM/HL7 workstation for PACS administrators.

**No installation required** — just run `PacsAdminTool.exe` or `PacsAdminToolWeb.exe`.
Can also be run locally with Python and pip, or deployed as a Docker container.

**Note:** This tool was built for my own professional use. The repository is not actively maintained and issues may not be addressed.

---

## Features

### Web UI Tabs

| Tab | Functionality |
|-----|--------------|
| **Dashboard** | What needs attention first (a node that does not answer, images in quarantine, a relay that cannot send), AE connectivity health check (batch C-ECHO all presets at once), service status, optional [monitoring](#monitoring) with alerts, a [connection test](#connection-test) per node with a report for the vendor, recent audit activity |
| **Search & retrieve** (C-FIND) | Patient/Study/Series/Image level C-FIND with query builder; multi-select results with checkboxes; bulk C-MOVE or C-GET retrieve |
| **Study Diagnosis** | Find out why a study does not transfer or export completely: lists it object by object, retrieves it (C-GET or C-MOVE), requests missing objects one by one, checks every object for damage, and tests which object types the intended receiver accepts; ends in a plain-language conclusion and a downloadable report |
| **C-STORE** | Send single files or entire folder trees to any Storage SCP; presentation contexts are negotiated from the files, so compressed and video (MPEG-2 / MPEG-4 AVC / HEVC) instances are sent in their own transfer syntax |
| **Import to Order** | Attach outside images, already in the PACS without an order or on a CD, to an order from the worklist: patient, accession number and Study UID come from the order, with a warning when the patient does not match; then send to the PACS |
| **DICOM Receiver** | Embedded DICOM SCP — receive C-STORE and C-ECHO; auto-saves files; inspect tags or delete files per-row; auto-purges files older than 24 h |
| **DMWL** | Full Modality Worklist query with export to CSV |
| **Storage Commit** | Send N-ACTION storage commitment requests; receive async N-EVENT-REPORT responses with committed/failed breakdown |
| **IOCM** | Send Instance Availability Notifications (delete/change notifications) |
| **Inspector & Editor** | Upload any `.dcm` file; browse all tags in a searchable tree; inline tag editor lets you change any value, then download the modified file or send it directly via C-STORE; Diff sub-tab compares two DICOM files tag-by-tag |
| **DICOM Validator** | Upload any `.dcm` file for conformance checking; validates file meta (group 0002), core UIDs, mandatory patient/study tags, pixel data consistency, UID collisions, and retired SOP classes; findings categorised as Error / Warning / Info |
| **SR Viewer** | Parse any DICOM Structured Report as an interactive collapsible tree; colour-coded type/relationship badges; DCM-coded concepts link to the NEMA PS3.16 standard; filter bar |
| **KOS Creator** | Build a DICOM Key Object Selection document (XDS-I manifest) from existing DICOM files |
| **DICOMize** | Convert non-DICOM files to DICOM: PDF → Encapsulated PDF, images (JPEG/PNG/BMP/TIFF/WebP) → Secondary Capture, video (MP4/MOV) → Encapsulated Video; download or send directly to a PACS via C-STORE |
| **Anonymizer** | Strip PHI from one or more DICOM files using a Basic or Full profile; optionally remove private tags and generate fresh Study/Series/Instance UIDs (batch-consistent); warns when burned-in pixel PHI is likely; reads the result back and withholds files in which the original patient can still be found; download result as a ZIP |
| **Anonymisation Relay** | Unattended de-identification gateway: each pipeline (project) has its own AE title and port — send a study from the PACS and it comes back de-identified (study number or one-way code), with burned-in text blacked out (RSNA CTP signature library + your own rules), headers cleaned per DICOM PS3.15 Basic Profile, and the original patient retrievable from the key list (audited) |
| **UID Remapper** | Generate fresh Study / Series / Instance UIDs for a batch of DICOM files while preserving internal referential integrity; preview the old→new UID mapping before downloading as ZIP |
| **DICOMDIR** | Read a DICOMDIR file and browse the Patient → Study → Series → Instance hierarchy; or generate a standards-compliant DICOMDIR from uploaded files/folder and download as ZIP |
| **DICOMweb** | QIDO-RS study/series/instance queries, STOW-RS multi-file upload, WADO-RS retrieve (packaged as ZIP); preset-based server configuration with Basic Auth and Bearer Token support |
| **HL7** | Send/receive HL7 v2 messages over MLLP; built-in templates for ORM, ORU, ADT, SIU, OML, QBP; saved messages with fill-in fields and a new control ID per send; deep **message inspector** with a hierarchical Segment → Field → Component → Sub-component tree, per-position HL7 definitions (v2.1–2.8.1) and structural analysis |
| **Settings** | Manage local AE title/port, remote AE presets, HL7 defaults, language, log level |
| **Logs** | Live view of application logs from `~/.pacs_admin_tool/logs/`; for administrators also a tamper check of the audit log and a list of changed settings |

---

## Automatic Update Notifications

Both the desktop GUI and the web UI check GitHub Releases on startup and show a **styled notification banner** when a newer version is available.

**Web UI** — a blue slide-in banner appears below the header bar:
- Shows the new version number and a link to the release page
- On `.exe` builds: a **"Download Update"** button downloads the new binary in the background; once ready it becomes **"Install & Restart"** — the swap and restart happen automatically

**Desktop GUI** — a matching blue banner appears between the header and tabs:
- Same Download / Install & Restart / View Release buttons
- Fires 3 seconds after startup in a background thread; the UI is never blocked

**Auto-update details:**
- Works for frozen PyInstaller executables (`PacsAdminTool.exe`, `PacsAdminToolWeb.exe`)
- Windows: a detached batch script performs the swap after the process exits, then relaunches
- Linux/macOS: the binary is replaced in-place and `os.execv()` restarts the process
- Docker: with the Docker socket mounted (opt-in, see the Docker section), admins get an **"Update & Restart"** button that runs `docker compose pull && docker compose up -d` on the host via a helper container; without the socket, manual pull instructions are shown
- Source-code installs: only the "View Release ↗" link is shown (no auto-update)
- Uses only Python standard-library modules (`urllib`, `json`, `threading`) — **no extra packages required**
- Results are cached for 1 hour; GitHub is never contacted more than once per hour

---

## System Tray Icon

Both the desktop GUI and the web server can show a **system tray icon** (notification area, bottom-right on Windows) when `pystray` and `Pillow` are installed. The app works without them, but system tray functionality will be disabled.

**Desktop GUI:**
- Closing the window (X button) minimises the app to the tray instead of quitting
- Double-click the tray icon or use the right-click menu to restore the window
- Right-click menu: *Show Window*, *Open Data Folder*, *Exit*

**Web Server:**
- The tray icon is the only visual indicator that the server is running (no console window)
- Right-click menu: *Open in Browser*, *Open Data Folder*, *Exit*
- No need to use Task Manager to stop the server — just click *Exit* in the tray menu

---

## Quick Start (Desktop GUI)

```bash
# 1. Install dependencies
pip install pydicom pynetdicom hl7

# 2. (Optional) Install system tray support
pip install pystray Pillow

# 3. Run
python main.py
```

---

## Quick Start (Web Version)

```bash
# 1. Install dependencies
pip install -r requirements-web.txt

# 2. (Optional) Install system tray support
pip install pystray Pillow

# 3. Run the web server
python webmain.py

# 4. Open in your browser
#    http://localhost:5000
```

A new installation is only reachable from the computer it runs on. To allow
other PCs on your network to connect, set **Settings → Web Server → Host** to
`0.0.0.0` and restart, or start it with:
```bash
python webmain.py --host 0.0.0.0
# Others can reach it at http://<your-ip>:5000
```
Serve it over HTTPS then (see below). The Docker image always listens on the
network, and installations from before this change keep their setting.

To use a different port:
```bash
python webmain.py --port 8080
```

To enable debug mode with auto-reload:
```bash
python webmain.py --debug --host 127.0.0.1
```

### HTTPS / TLS

The web UI handles logins and patient data, so on anything but a trusted, isolated
network you should serve it over HTTPS. Two options:

**Built-in TLS** — pass a PEM certificate and key:
```bash
python webmain.py --cert /path/to/cert.pem --key /path/to/key.pem
# UI is now at https://localhost:5000
```
For internal use a self-signed certificate works (browsers will show a one-time warning):
```bash
openssl req -x509 -newkey rsa:4096 -nodes -days 825 \
  -keyout key.pem -out cert.pem -subj "/CN=$(hostname)"
```
When TLS is enabled the session cookie is automatically marked `Secure`.

**Reverse proxy (recommended for Docker / production)** — let nginx, Caddy or
Traefik terminate HTTPS and make the app reachable **only** through the proxy
(bind it to `127.0.0.1`, or publish the Docker port on `127.0.0.1` only).
Then enable **Settings → Security → Running behind an HTTPS reverse proxy**
(or set `PACS_BEHIND_HTTPS_PROXY=1`) and restart. In that mode the app:

- records the real client address from `X-Forwarded-For` in the audit log;
- marks the session cookie `Secure`, so it is only sent over HTTPS.

Only enable it when the proxy is the sole way in — otherwise a client could
send its own `X-Forwarded-For` header.

nginx (remember to proxy the WebSocket upgrade for `/socket.io/`):
```nginx
location / {
    proxy_pass http://127.0.0.1:5000;
    proxy_http_version 1.1;
    proxy_set_header Upgrade $http_upgrade;
    proxy_set_header Connection "upgrade";
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_set_header X-Forwarded-Host $host;
}
```

Caddy (sets the forwarding headers and handles WebSockets automatically):
```
pacsadmin.hospital.local {
    reverse_proxy 127.0.0.1:5000
}
```

Docker Compose, reachable only from the proxy on the same host:
```yaml
    ports:
      - "127.0.0.1:5000:5000"
    environment:
      - PACS_BEHIND_HTTPS_PROXY=1
```

### First-time setup code

Until the first administrator exists, `/setup` asks for a one-time **setup
code**, so whoever reaches the server first cannot claim it. The code is
printed to the console at startup and stored in `setup_code.txt`
in the data folder (Docker: `docker logs pacsadmintool`). The file is removed
once the administrator account has been created. For automated deployments
you can preset the code with the `PACS_SETUP_CODE` environment variable.

### Sessions and logging

- Users are logged out after **30 minutes** without activity (configurable in
  Settings → Security). Changing a password or deleting a user ends that
  user's other sessions immediately.
- A session lasts at most **12 hours**, and logging out ends it on the server
  too: a copied cookie no longer works.
- After 5 wrong passwords for an account from one address, that address has to
  wait a minute between attempts. Addresses that logged in to the account before are not
  affected by guesses made elsewhere.
- Only administrators can read the logs, start or stop the DICOM receiver and
  the HL7 listener, and change settings that apply to everyone.
- The **audit log** (`logs/audit.log`) records logins, configuration changes
  and every access to patient data: queries with their search criteria and
  the patient IDs returned, and opening received images, series and HL7
  history. It is kept for 365 days by default and is only visible to admins.
- Configuration changes are recorded with their **old and new values**
  (passwords, tokens and webhook addresses are masked).
- Audit records are **sealed in a chain**: Logs → *Check for tampering* shows
  records that were edited, inserted or removed. The seal key is in
  `audit_chain.json` in the data directory — include it in your backup. It
  protects against edits to the log files; somebody with full access to the
  data directory can still replace both.
- The whole log folder is capped at **500 MB**; when that is reached the
  oldest logs are removed first (application logs before audit logs).

### Limits and network access

- **Who may send:** the DICOM receiver and the HL7 listener accept every sender
  until you fill in the allowed AE titles and addresses in Settings. The
  dashboard warns administrators while a listener is open to everyone.
- **DICOMweb:** regular users can only use servers that an administrator added
  to the system presets. Stored passwords and tokens are never shown again and
  are not part of an exported configuration. They are stored readable in
  `config.json`, so protect the data folder.
- **Uploads** are limited to 2 GB per request (Settings → Security), pictures to
  60 million pixels and HL7 messages to 20 MB.
- **Files** are only readable by the account the program runs as. On Linux you
  can set `PACS_UMASK` (e.g. `027`) if a group must read the received images.
- The built-in web server is meant for a small group of users. On a larger
  network, put a reverse proxy in front of it.
- The Docker container runs as root, but without extra system rights when you
  use the supplied `docker-compose.yml`.

---

## Run as a Windows Service

The web server can be installed as a Windows service, so it starts with
Windows and keeps running when nobody is logged on — handy for the DICOM
receiver, the HL7 listener and the anonymisation relay. Open a Command Prompt
in the folder with `PacsAdminToolWeb.exe` and run:

```bat
PacsAdminToolWeb.exe --install-service
```

Windows asks for administrator rights, then the service **PACS Admin Tool**
(service name `PACSAdminTool`) is installed, set to start automatically and
started. It is restarted automatically if it stops unexpectedly.

- **Data folder** — the service uses the data folder of the user who installed
  it (`%USERPROFILE%\.pacs_admin_tool`), so your settings, accounts, presets
  and key lists carry over. Use `--data-dir D:\PacsData` to choose another
  folder.
- **Options** — `--host`, `--port`, `--cert`/`--key` and `--data-dir` given
  together with `--install-service` are stored in the service. Without them,
  host and port follow the web server settings in `config.json`.
- **Several instances** — install with `--service-name PacsTest --port 5001`
  (and a separate `--data-dir`) to run a second instance next to the first.
- **Account** — the service runs as LocalSystem. To use another account,
  change it under *Log On* in `services.msc`; that account needs access to the
  data folder and to the `.exe` folder (for updates).
- **No tray icon** — a service has no desktop. Open the web UI in a browser;
  starting `PacsAdminToolWeb.exe` by hand while the service runs simply opens
  the browser. Close a copy started by hand (tray icon → *Exit*) before
  installing the service: both cannot use the same port.
- **Updates** — *Install & Restart* in the web UI replaces the `.exe` and
  starts the service again.
- **Logs** — in the data folder's `logs` folder; start and stop messages and
  start-up failures also appear in the Windows Event Viewer (Application log).

Stop, start or restart it in `services.msc`, or with `sc stop PACSAdminTool` /
`sc start PACSAdminTool`. To remove it (the data folder is kept):

```bat
PacsAdminToolWeb.exe --uninstall-service
```

Running from source works the same way (`python webmain.py --install-service`)
but needs `pip install pywin32`; the `.exe` is recommended.

---

## Quick Start (Docker)

The web server is available as a pre-built Docker image on the GitHub Container Registry.
No Python installation required — Docker is all you need.

### Using docker-compose (recommended)

Copy the `docker-compose.yml` from this repository and run:

```bash
docker compose up -d
```

Then open **http://localhost:5000** in your browser.

Config and logs are stored in a named Docker volume (`pacs_data`) so they survive container restarts and upgrades.

To upgrade to a newer version:

```bash
docker compose pull
docker compose up -d
```

**One-click updates from the web UI (optional):** mount the Docker socket into
the container by uncommenting this line in `docker-compose.yml`:

```yaml
    volumes:
      - pacs_data:/data
      - /var/run/docker.sock:/var/run/docker.sock
```

When an update is available, admins then see an **"Update & Restart"** button in
the update banner and the About tab. Clicking it launches a temporary helper
container (`docker:cli`) that runs `docker compose pull && docker compose up -d`
on this compose project — the container is replaced with the new image and the
page reloads automatically.

> ⚠️ **Security note:** mounting the Docker socket gives the container full
> control over the Docker daemon on the host (root-equivalent). Only enable
> this on hosts you trust, and keep the web UI behind authentication and,
> ideally, a reverse proxy with TLS. The update action is restricted to admin
> users and written to the audit log.

---

### docker-compose.yml options explained

```yaml
services:
  pacsadmintool:
    image: ghcr.io/bobvmierlo/pacsadmintool:latest
    container_name: pacsadmintool
    restart: unless-stopped

    ports:
      - "5000:5000"       # Web UI — change the left number to use a different host port
                          # e.g. "8080:5000" to reach the UI at http://your-server:8080

      # Uncomment these if you want the built-in listeners to accept traffic
      # from outside the container. The left (host) port must match what you
      # configure in the Settings tab inside the app.
      #- "11112:11112"    # DICOM Storage SCP (C-STORE / C-ECHO receiver)
      #- "2575:2575"      # HL7 MLLP listener

    volumes:
      - pacs_data:/data   # Named volume — stores config.json and log files.
                          # Replace with a bind-mount if you prefer a specific path
                          # on the host, e.g.: - /opt/pacsadmin:/data

      # Optional: enables the one-click "Update & Restart" button in the web UI
      # (admins only). See the security note above before enabling.
      #- /var/run/docker.sock:/var/run/docker.sock

    environment:
      # PACS_DATA_DIR is already set to /data inside the image.
      # Only override this if you change the volume mount point above.
      # - PACS_DATA_DIR=/data

volumes:
  pacs_data:
```

**Key settings at a glance:**

| Option | What it does |
|--------|-------------|
| `"5000:5000"` | Maps host port → container port. Change the left number to expose the UI on a different host port. |
| `"11112:11112"` | Required if you want to receive DICOM via C-STORE from external systems. Must match the SCP port in Settings. |
| `"2575:2575"` | Required if you want to receive HL7 messages from external systems. Must match the HL7 listener port in Settings. |
| `pacs_data:/data` | Named volume for persistent storage. Swap for a bind-mount (e.g. `/opt/pacsadmin:/data`) if you need direct host-filesystem access to your config or logs. |
| `restart: unless-stopped` | The container restarts automatically after a reboot or crash. Use `no` to disable, or `always` to restart even after a manual `docker stop`. |
| `/var/run/docker.sock:...` | Optional. Enables one-click updates from the web UI. Grants the container control over the host's Docker daemon — enable only on trusted hosts. |

---

### Running without docker-compose

```bash
docker run -d \
  --name pacsadmintool \
  --restart unless-stopped \
  -p 5000:5000 \
  -v pacs_data:/data \
  ghcr.io/bobvmierlo/pacsadmintool:latest
```

---

## Build a Portable .exe (Windows)

```bat
# One command:
build.bat
```

This produces `dist\PacsAdminTool.exe` — a single executable with no external dependencies.

### Manual build steps:
```bash
pip install -r requirements.txt
pyinstaller pacs_tool.spec --clean --noconfirm
```

---

## Build on Linux / macOS

```bash
chmod +x build.sh
./build.sh
# Output: dist/PacsAdminTool
```

---

## Configuration

Settings are saved to `~/.pacs_admin_tool/config.json` automatically.
Logs are written to `~/.pacs_admin_tool/logs/` with automatic 7-day rotation.

When running in Docker the data directory is `/data` inside the container
(controlled by the `PACS_DATA_DIR` environment variable). Mount a volume there
to keep your config and logs across restarts — see the Docker section above.

### Remote AE Presets
Add your PACS, RIS, and modality AE entries in the **Settings** tab.
They become available as a dropdown in every other tab.

### Language
The UI supports English and Dutch. Switch languages in the **Settings** tab.

---

## DICOM Operations Reference

Every tab that connects to another node has a **Call as** field: the AE title
to identify as, for example `CT1`, to see what the PACS does for that device.
Leave it empty to use the local AE title.

### Connection test

*Test connection* (Dashboard, next to the AE fields, and in Settings) checks one
node completely: network, association, C-ECHO, C-FIND, C-GET, C-MOVE to our own
AE title, whether the DICOM Receiver is running, and which image types and
services the node accepts. Each step explains in plain language what is wrong.
The queries use a study that cannot exist, so no patient data is requested. The
result can be saved as a text report for the vendor.

### Monitoring

Settings → *Monitoring* (administrators, off by default) sends a C-ECHO to the
system AE presets every few minutes. An alert goes out after a configurable
number of misses in a row, and another when the node is back. For the
anonymisation relay it reports new objects in quarantine, sending that keeps
failing, and a receiver that cannot start.

Alerts go to a webhook: an Adaptive Card for Microsoft Teams (Power Automate
workflow), or `{"text": …}` for Slack, Mattermost and others. They contain node
and project names, never patient data. Alerts that cannot be delivered are kept
and retried. The server needs outbound HTTPS access to the webhook.

### Import to Order

1. Find the study that is in the PACS without an order (Sectra: "missing RIS")
   and retrieve it, or choose a CD or folder.
2. Choose the order from the worklist. The patient in the images is compared
   with the one in the order; a contradiction has to be confirmed and is audited.
3. Send to the PACS.

Retrieving uses C-GET, or C-MOVE when the PACS does not offer that. The original
study is never changed or deleted, so cleaning it up is left to the PACS. Because
of that, an incomplete retrieve has to be confirmed, and after sending the tool
asks the PACS whether it lists every new image and whether images were added to
the original in the meantime.

Patient data, accession number and Study Instance UID come from the order; series
and images get new UIDs that are derived from the old ones, so a second import of
the same images gives no duplicates. The previous values are kept in the *Original
Attributes Sequence*. Images from a CD can keep all original UIDs. The files are
deleted after sending, or after 4 hours.

### C-FIND
- Supports Patient Root and Study Root query models
- Query levels: PATIENT, STUDY, SERIES, IMAGE
- Wildcard matching supported (e.g. `SMITH*` for patient name)
- Results shown in a table with checkboxes for bulk selection

### C-MOVE
- Retrieve one or more C-FIND results to a destination AE
- Destination must have your local AE registered as a known source
- Bulk mode: select multiple rows and retrieve sequentially

### C-GET
- Alternative to C-MOVE — pulls files directly into the application without requiring an inbound port on the destination
- Not supported by all PACS systems (optional per DICOM standard)
- See the **Help** tab for a full C-MOVE vs C-GET comparison

### C-STORE
- Sends files using all common Storage SOP classes
- Recursive folder scanning supported

### DMWL
- Queries ModalityWorklistInformationFind SOP
- Filters: patient, date, modality, AE title, accession
- CSV export of results

### Storage Commitment
- Sends N-ACTION with a list of SOP Class/Instance UID pairs
- Async N-EVENT-REPORT arrives on a separate inbound association (requires the DICOM Receiver to be running)
- Displays committed/failed counts and per-UID failure reason codes

### IOCM
- Sends Instance Availability Notification (N-CREATE)
- Marks instances as UNAVAILABLE for delete notifications
- Per PS3.4 Annex KK

### DICOM Receiver (SCP Listener)
- Runs a DICOM SCP in the background
- Accepts C-STORE (all common modalities), C-ECHO, and Storage Commitment N-EVENT-REPORT callbacks
- Accepts uncompressed, JPEG, JPEG-LS, JPEG 2000 and RLE pixel data, plus encapsulated video (MPEG-2, MPEG-4 AVC/H.264, HEVC/H.265) for the Video Endoscopic / Microscopic / Photographic SOP classes
- Saves received files to a configurable directory
- Per-file Inspect (full tag browser) and Delete actions in the Files on Disk table
- **Video playback**: encapsulated video instances play in a built-in player instead of going through the image viewer, which has no MPEG decoder. Streams already wrapped in MP4 play as-is; a raw MPEG-2 or Annex B bitstream is converted on the fly when `ffmpeg` is on the server's PATH
- **Auto-purge**: files older than 24 hours are deleted on startup and nightly at 01:00 to prevent patient data from lingering

### Inspector & Editor
Two sub-tabs in one panel — no PACS connection required.

**Inspect & Edit sub-tab:**
- Upload any `.dcm` file and browse all tags in a searchable, collapsible tree
- Sequence (SQ) elements expand inline; binary data shown as byte-length summary
- Click **Edit Tags…** to open the inline Tag Editor: change any tag value in-place, track pending changes, then **Download Modified File** or **Send to PACS** via C-STORE

**Diff sub-tab:**
- Select two `.dcm` files (File A and File B) and click **Compare**
- Results table shows every tag with its status: **Changed** / **Only in A** / **Only in B** / **Identical**
- Toggle "Show differences only" to filter out identical tags
- Colour-coded rows: yellow = changed, red-tint = only in A, green-tint = only in B

### Study Diagnosis
Explains why a study arrives incompletely or cannot be exported or forwarded. Start it with **Diagnose** on the Search & retrieve page, or enter an archive and a Study UID / accession number.

| Step | What it tells you |
|------|-------------------|
| Query (C-FIND) | Announced versus listed objects, **objects versus frames** (one echo loop is one object with many frames), vendor-specific SOP classes, objects on offline storage |
| Compare *(optional)* | Which objects of another archive, such as the original source, never arrived |
| Retrieve (C-GET / C-MOVE) | Which objects the archive cannot deliver; missing objects are requested one by one, so the status code belongs to a specific object |
| Check | Cut-off or damaged images, missing frames, unreadable tags, wrong, missing or duplicate UIDs, conformance errors |
| Test receiver *(optional)* | Which SOP classes and transfer syntaxes the receiver accepts. This is association negotiation only: **no images are sent** |

- Retrieved copies are deleted right after they are checked, and the study itself is never changed
- The report contains no patient name or ID, but it does contain the Study UID
- C-MOVE requires the archive to know this tool's AE title, address and port; a running DICOM Receiver is shared and keeps working for other senders
- One diagnosis runs at a time; every run is written to the audit log

### DICOM Validator
Performs a **DICOM conformance check** on any `.dcm` file without sending it to a PACS.

**Check categories:**

| Category | What is verified |
|----------|-----------------|
| File Meta | Group 0002 present, `MediaStorageSOPClassUID` matches `SOPClassUID`, transfer syntax present |
| Core UIDs | `SOPClassUID`, `SOPInstanceUID`, `StudyInstanceUID`, `SeriesInstanceUID` — all present, valid UID format |
| Patient module | Type 2 tags `PatientName`, `PatientID`, `PatientBirthDate`, `PatientSex` present (blank is allowed) |
| Study module | `StudyDate`, `StudyTime`, `AccessionNumber`, `ReferringPhysicianName` — presence and format |
| Pixel data | `PixelData` present for image SOP classes; consistency of `Rows`, `Columns`, `BitsAllocated`, `SamplesPerPixel` |
| UID collisions | Detects Study/Series/Instance UIDs that are identical (copy-paste errors) |
| SOP class | Flags retired SOP classes |
| Private tags | Reports the number of private (odd-group) tags present |

**Severity levels:**
- **Error** — non-conformant; likely to cause import/routing failures in a PACS
- **Warning** — technically valid but unusual; may cause interoperability issues
- **Info** — informational only; no action required

**Requirements:** Only `pydicom` (already bundled) — no extra packages.

### UID Remapper
Generates fresh Study / Series / Instance UIDs for a batch of DICOM files while preserving internal referential integrity.

**Why you need this:** Most PACS systems reject a C-STORE when the StudyInstanceUID already exists in their database. The UID Remapper creates brand-new UIDs so the study can be re-imported as a fresh study.

**Remap levels:**

| Level | Tags replaced |
|-------|--------------|
| Study only | `StudyInstanceUID` (0020,000D) |
| Study + Series | `StudyInstanceUID` + `SeriesInstanceUID` (0020,000E) |
| Study + Series + Instance | All three + `SOPInstanceUID` (0008,0018) + file meta `MediaStorageSOPInstanceUID` |

**Workflow:**
1. Select one or more DICOM files
2. Choose a remap level (default: all UIDs)
3. Optionally set a custom UID prefix (default `2.25.` — UUID-based, globally unique without a registered root)
4. Click **Preview** to inspect the old→new UID mapping before committing
5. Click **Download Remapped ZIP** to get the modified files
6. C-STORE via the C-STORE tab or upload via DICOMweb STOW-RS

All files from the same original study receive the same new `StudyInstanceUID`, maintaining referential integrity across a multi-file set.

### Anonymizer
- Upload one or more DICOM files
- **Basic profile**: removes patient identifiers and institution details
- **Full profile**: additionally removes study/series descriptions and other potentially identifying fields
- **Remove private tags** (on by default): strips all odd-group (vendor private) elements, a common hiding place for PHI
- **Generate new UIDs** (on by default): replaces Study/Series/SOP Instance UIDs with fresh `2.25.` UIDs, consistently across the whole batch so referential integrity is preserved — the original UIDs are a re-identification vector
- **Burned-in PHI warnings**: files with `BurnedInAnnotation=YES`, or modalities that typically burn patient data into the pixels (US, SC, OT, XC, ES), are flagged in `ANONYMIZATION_WARNINGS.txt` inside the ZIP — tag anonymisation cannot clean pixel data, so review those images visually
- **Check afterwards**: every result is read back and searched for the original name, numbers and UIDs. In texts they are masked; a file in which they can still be found is withheld and listed. The relay does the same and sends such objects to quarantine
- Replacement patient name and ID can be specified
- Output downloaded as a ZIP archive

### Anonymisation Relay

An always-on de-identification gateway, modelled on RSNA CTP and Karnak. Anyone who can send a study from the PACS can use it — no files to download or upload.

**How it works.** An administrator creates a *pipeline* per project or use case. Each pipeline listens on its own AE title and port (it starts with the server and keeps running). A user sends a study from the PACS to that AE; the relay then, per instance:

1. **Receives** and spools it to disk — the sender gets an immediate success and nothing is lost if the server restarts.
2. **Filters**: selected modalities only, an optional condition (CTP syntax), structured reports dropped / cleaned / emptied. Encapsulated PDF/CDA and vendor raw data are never forwarded.
3. **Blacks out burned-in text**: the first matching *blackout rule* (one editable list that starts with the RSNA CTP burned-in annotation library — ~50 known CT dose screens and ultrasound layouts — plus your own rules) is applied to every frame. Compressed images are decoded and stored uncompressed. Images that probably hold burned-in text but match no rule — ultrasound, secondary captures, dose/protocol screens, `BurnedInAnnotation=YES` — go to **quarantine** instead of being sent.
4. **De-identifies the header** with the actions of DICOM PS3.15 Table E.1-1 (generated from the standard, see `tools/generate_ps315_table.py`), also inside sequences, plus options: retain safe private tags (Table E.3.10-1), patient characteristics, device or institution identity, descriptions, extra keep/remove tags; dates removed, kept or shifted per patient. UIDs are replaced with HMAC-derived `2.25.` UIDs — the same study always gets the same new UIDs, so resending does not create duplicates and references between objects stay intact. Overlays and curves are removed; `PatientIdentityRemoved` and the De-identification Method (Code) Sequence record what was done. Optional clinical trial attributes.
5. **Sends the result** back to the PACS it came from (matched by calling AE title in Remote AE presets) or to a fixed preset, in batches, retrying with back-off until delivered.

**Pseudonymise or anonymise.**
- *Pseudonymise*: the patient gets a study number (`PREFIX` + counter, e.g. `STUDY-0001`), stored in the key list. Register patients by hand (original patient ID, optional study number and name — empty means the next number), by CSV import, or let the relay assign the next number; a pipeline can also accept *only* pre-registered patients (others are quarantined, and can be registered and released straight from the quarantine list). Administrators can correct a key list entry (e.g. a typo in the patient ID) or delete it; the tool warns when studies were already sent under that study number, because those keep the values they were sent with.
- *Anonymise*: a one-way code (per patient or per study); no key list is kept.

**Looking up the original patient.** In the *Look up original patient* card, enter a study number, new or original accession number, study UID or original patient ID. Per pipeline you choose whether all users or only administrators may do this; every lookup, key-list view and export is written to the audit log.

**Quarantine and blackout rules.** Open a quarantined image, drag rectangles over the patient data and save it as a rule — the condition is pre-filled from the image (modality, manufacturer, model, size) — then release it; other images waiting for the same device are re-checked in one go. Quarantined originals are deleted after 14 days (configurable).

**Managing blackout rules.** All rules — the standard RSNA CTP library and your own — live in one file, `<data dir>/relay/pixel_rules.script`, and are checked from top to bottom (the first active match wins). The *Pixel blackout rules* card lists them with search and category filters; per rule you can switch it on or off, move it up or down, and edit it in a form: name, category, note, the condition (a simple builder for "all of these must match", or CTP text syntax with live validation) and the regions (typed in, or drawn on a sample image, which also shows whether the condition matches that image). A built-in help panel explains the condition syntax and regions with examples. Further: *Test a DICOM file* highlights the rule that matches a sample image, *Restore missing standard rules* brings back deleted CTP rules, *Reset* returns to the standard set, and the file can be downloaded, imported from a CTP `DicomPixelAnonymizer` script (add new rules or replace all) or edited as text. The file stays CTP-compatible: extra settings are `## category:`, `## disabled` and `## note:` comment lines. On upgrade from v3.7, existing own rules are placed above the standard rules.

**Importing an RSNA CTP setup.** *Import CTP…* reads CTP's `config.xml` plus the scripts it uses (or a ZIP of the CTP folder) and turns every CTP pipeline with a DicomImportService into a relay pipeline: port and accepted AE titles/hosts, DicomFilter script → filter condition, DicomPixelAnonymizer script → blackout rules on top of the list (rules that are already there are skipped; negative offsets from the right/bottom edge are supported), DicomAnonymizer script (XML or the older properties format) → identity mode, dates, UIDs, private tags, kept/removed attributes and clinical trial attributes, the lookup table's Patient ID entries → study number registry, and DicomExportService → destination (an existing Remote AE preset, or a new one). The relay keeps the PS3.15 Basic Profile as its baseline, so the preview lists per pipeline what was taken over exactly, what is approximated (e.g. a fixed CTP `@incrementdate` becomes a per-patient shift; `@hash` codes differ from CTP's) and what is not supported. Nothing is saved until you confirm; imported pipelines start disabled so they do not clash with a CTP that is still running.

Storage: `<data dir>/relay/` — `pipelines.json`, `pixel_rules.script`, the per-pipeline spool/quarantine folders and `keystore.sqlite` (key list, study mapping and the per-pipeline secrets; owner-only permissions). **Back up `keystore.sqlite`**: without it study numbers cannot be traced back and new studies of known patients get new numbers. With Docker, publish each pipeline's port in `docker-compose.yml`.

Always check a sample of the output before data leaves the hospital: a rule only covers the device layouts it was written for.

### DICOMDIR
- **Reader**: upload a DICOMDIR file to browse the Patient → Study → Series → Instance hierarchy
- **Generator**: upload individual DICOM files or an entire folder; a standards-compliant DICOM File Set (DICOMDIR + organised instance files) is generated using `pydicom.FileSet` and returned as a downloadable ZIP

### DICOMweb (QIDO-RS / STOW-RS / WADO-RS)
Implements all three DICOMweb services defined in **DICOM PS3.18** as an HTTP-based alternative to the traditional C-FIND / C-STORE / C-MOVE workflow.

**Server configuration:**
- Base URL, authentication type (None / Basic / Bearer Token), and credentials are entered once per session or loaded from a named preset
- Presets are saved in `config.json` under `dicomweb_presets` and are available in the dropdown on every session start

**Sub-tabs:**

| Sub-tab | Service | What it does |
|---------|---------|-------------|
| **QIDO-RS** | Query based on ID for DICOM Objects | Queries studies, series, or instances using standard DICOM attributes as URL parameters; results rendered in a sortable table |
| **STOW-RS** | Store Over the Web | Uploads one or more local `.dcm` files to the server using a `multipart/related; type=application/dicom` POST |
| **WADO-RS** | Web Access to DICOM Objects | Retrieves one or more DICOM instances from the server; the server packages the `multipart/related` response into a `.zip` file for convenient download |

**Authentication:**
- **None** — plain HTTP/HTTPS, no credentials
- **Basic** — HTTP Basic Auth (username + password encoded as Base64)
- **Bearer Token** — `Authorization: Bearer <token>` header (OAuth 2.0 / API keys)

**Requirements:** `requests` library (`pip install requests`); already included in `requirements.txt` and `requirements-web.txt`.

### SR Viewer
Parses any DICOM Structured Report and renders it as an **interactive collapsible tree**.

**Supported SR SOP classes:**
- Basic Text SR, Enhanced SR, Comprehensive SR, Comprehensive 3D SR
- X-Ray Radiation Dose SR, Patient Radiation Dose SR, Enhanced X-Ray Radiation Dose SR
- Mammography CAD SR, Chest CAD SR, Colon CAD SR
- Simplified Adult Echo SR
- Acquisition Context SR, Implantation Plan SR
- Key Object Selection (KOS)
- And any other SR SOP class (generic fallback)

**Supported content item types:** `CONTAINER`, `NUM` (with units), `TEXT`, `CODE`, `IMAGE`, `UIDREF`, `PNAME`, `DATE`, `TIME`, `DATETIME`, `SCOORD`, `SCOORD3D`, `TCOORD`, `COMPOSITE`, `WAVEFORM`

**Tree viewer features:**
- `CONTAINER` items render as collapsible sections with a ▼/▶ toggle; click to expand/collapse
- Colour-coded type badges (amber for NUM, purple for CODE, green for TEXT, …)
- Relationship badges (CONTAINS, HAS OBS CONTEXT, INFERRED FROM, …)
- Concept names coded in the DCM scheme are clickable links to **NEMA PS3.16** (opens in a new tab)
- Filter bar — live search across concept names and values; results shown as a flat table
- Expand all / Collapse all controls
- "View Raw DICOM Tags" button opens the full attribute list for low-level inspection

### DICOMize
Converts non-DICOM files into valid DICOM objects using only the libraries already bundled in the tool (pydicom + Pillow — no extra packages required).

**Sub-tabs:**

| Sub-tab | Input | Output DICOM SOP Class | Notes |
|---------|-------|------------------------|-------|
| PDF | Any PDF file | Encapsulated PDF Storage (`1.2.840.10008.5.1.4.1.1.104.1`) | PDF bytes stored verbatim |
| Images | JPEG, PNG, BMP, TIFF, WebP, JFIF … | Secondary Capture Image Storage (`1.2.840.10008.5.1.4.1.1.7`) | Converted to 8-bit RGB; one `.dcm` per image |
| Video | MP4, MOV … | Video Photographic Image Storage (`1.2.840.10008.5.1.4.1.1.77.1.4.1`) | Transfer syntax follows the codec in the file — MPEG-4 AVC/H.264, HEVC/H.265 or MPEG-2; video stored verbatim |

**Shared patient & study data card** sits above the sub-tabs and is shared across all three. Fill it in once per session. Click the header to collapse it after filling.

- Study Instance UID — enter to link to an existing study, or click **Generate** (RFC 4122 / `2.25.…` style UID)
- **Download DICOM** — converts and triggers a browser download (`.dcm` or `.zip` for multiple images)
- **Send to PACS** — converts then immediately C-STOREs to the specified remote AE; supports presets from Settings

### KOS Creator
Builds a DICOM **Key Object Selection** document (SOP `1.2.840.10008.5.1.4.1.1.88.59`) that can be used as an **XDS-I manifest** when publishing a study to an IHE XDS domain.

**Workflow:**
1. Load one or more DICOM files — the tool extracts patient, study, series, and instance metadata automatically.
2. Review and edit the study/patient fields and the referenced instance list if needed.
3. Choose a document title (Of Interest, For Referring Provider, XDS-I Manifest, etc.).
4. Create & Save the KOS as a `.dcm` file, or Create & Send it directly via C-STORE.

**Instance list format** (one line per instance, `#` lines are comments):
```
# SeriesUID | SOPClassUID | SOPInstanceUID
1.2.3.4.5|1.2.840.10008.5.1.4.1.1.2|1.2.3.4.5.6.7
```

The generated KOS includes:
- `ContentSequence` with IMAGE items and observer context
- `CurrentRequestedProcedureEvidenceSequence` (required by DICOM PS3.3 C.17.6)
- Proper file meta with Explicit VR Little Endian transfer syntax
- All nine CID 7010 document titles, including `XDS-I Manifest (DCM:113500)`

---

## HL7 Message Templates

| Template | Description |
|----------|-------------|
| ORM^O01 | Radiology order |
| OML^O21 | Lab order |
| ORU^R01 | Observation/report result |
| ADT^A04 | Patient registration |
| ADT^A08 | Patient update |
| ADT^A23 | Delete visit |
| SIU^S12 | Schedule appointment |
| SIU^S15 | Cancel appointment |
| QBP^Q22 | Patient demographics query (PDQ) |

All templates are editable before sending. Raw HL7 text can also be pasted directly.

Fields such as `{accession}`, `{pid}` or a name of your own like `{ward}` stay in
the message and are filled in when it is sent; `{ts}` and `{msgid}` are automatic.
Messages can be saved under a name, with their destination, for all users. They are
stored in `hl7_templates/` in the data directory, so they survive an update.

---

## Requirements

**Desktop version:**
- Python 3.12+
- pynetdicom
- pydicom
- hl7

**Optional:**
- pystray (system tray icon)
- Pillow (icon rendering for tray)
- PyInstaller (build only)

**Web version (additional):**
- flask
- flask-socketio
- simple-websocket
- requests (DICOMweb tab)
- numpy, Pillow (image previews, relay pixel blackout)
- python-gdcm (decodes JPEG Lossless / JPEG-LS / JPEG 2000 for the relay's blackout)

The compiled `.exe` has **no runtime requirements**.

---

## Network Ports

| Service | Default Port |
|---------|-------------|
| Local DICOM SCP | 11112 |
| HL7 MLLP Listener | 2575 |
| Web UI | 5000 |
| Anonymisation relay pipelines | one per pipeline, chosen when you create it |

Configure in **Settings** tab or `~/.pacs_admin_tool/config.json`.

---

## Open-source credits

The web UI bundles the following JavaScript libraries (all served locally, no CDN):

| Library | Version | Author / Project | License | Link |
|---------|---------|-----------------|---------|------|
| **dwv** (DICOM Web Viewer) | 0.33 | Yves Martelli | GPL-3.0 | [github.com/ivmartel/dwv](https://github.com/ivmartel/dwv) |
| **Konva** | 8.4.2 | Anton Lavrenov | MIT | [github.com/konvajs/konva](https://github.com/konvajs/konva) |
| **JSZip** | 3.10.1 | Stuart Knightley | MIT / GPL-3.0 | [github.com/Stuk/jszip](https://github.com/Stuk/jszip) |
| **magic-wand-tool** | 1.1.7 | Ryasnoy Paul | MIT | [github.com/Tamersoul/magic-wand-js](https://github.com/Tamersoul/magic-wand-js) |
| **Socket.IO** (client) | 4.7.2 | Guillermo Rauch | MIT | [github.com/socketio/socket.io](https://github.com/socketio/socket.io) |

The DICOM decoder Web Worker scripts bundled under `web/static/decoders/` originate from the **dwv** project and its upstream sources:

- `decoders/pdfjs/` — JPEG 2000 / JPEG Baseline decoders adapted from [Mozilla PDF.js](https://github.com/mozilla/pdf.js) (Apache-2.0)
- `decoders/rii-mango/` — JPEG Lossless decoder from [rii-mango/jpeg-lossless-decoder-js](https://github.com/rii-mango/JPEG-Lossless-decoder-JS) (MIT)
- `decoders/dwv/` — RLE decoder from the dwv project (GPL-3.0)

The anonymisation relay builds on:

- **RSNA Clinical Trial Processor (CTP)** — the built-in burned-in annotation library (`dicom/deid/pixel_library.py`) is CTP's `DicomPixelAnonymizer.script`, compiled by John Perry and the CTP community ([github.com/johnperry/CTP](https://github.com/johnperry/CTP), RSNA public license); the condition and signature syntax is CTP-compatible.
- **DICOM PS3.15 Annex E** (NEMA) — attribute actions and the safe private attribute list are generated from the standard's DocBook source.
- **Karnak** ([github.com/OsiriX-Foundation/karnak](https://github.com/OsiriX-Foundation/karnak)) — design inspiration for per-destination pipelines and HMAC-based pseudonymisation; no code is copied.
