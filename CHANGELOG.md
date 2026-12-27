# Changelog

## v5.1.0 — 2026-12-27

### Fixed — [#192](https://github.com/bobvmierlo/PACSAdminTool/pull/192)

- The DICOM receiver now tells the sender when an image could not be saved, and never overwrites an existing image.
- Logging out now also ends the session on the server, and login attempts made at the same moment are all counted.
- The users file can no longer be damaged by changes made at the same time or by a crash while saving.
- The anonymizer and UID remapper now give files in the ZIP neutral names.
- CSV exports are now safe to open in Excel.

### Improved — [#192](https://github.com/bobvmierlo/PACSAdminTool/pull/192)

- **Safety limits** — limits on uploads, image sizes, HL7 messages, search patterns and connections.
- **Security warnings** — the dashboard warns administrators when a receiver accepts every sender or the connection is not encrypted.
- **Hidden secrets** — DICOMweb passwords and tokens are no longer shown in the browser.
- **Personal language** — language is now a setting for each user.
- **Offline API documentation** — the API documentation works without internet access.

### Breaking — [#192](https://github.com/bobvmierlo/PACSAdminTool/pull/192)

- Everyone has to log in again once after updating, and a session now lasts at most 12 hours.
- Only administrators can start or stop the receivers, read logs and change shared settings.
- Regular users can only use DICOMweb servers from the system presets; ask an administrator to add any server you need.
- New installations only accept connections from the same computer until Settings → Web Server → Host is changed. Existing installations keep their setting, and the Docker image still listens on the network.
- The Docker Compose setup no longer grants extra system rights; if you relied on them, add them back yourself.

## v5.0.0 — 2026-12-27

### Fixed — [#191](https://github.com/bobvmierlo/PACSAdminTool/pull/191)

- On a phone, the menu in the web version had no close button.

### New — [#191](https://github.com/bobvmierlo/PACSAdminTool/pull/191)

- **Menu on the left** — the web version's pages are now in a menu on the left, grouped into search, send and receive, files, and de-identify, so tabs such as Settings no longer drop off the screen.
- **Your own menu** — under Settings → My Preferences each user chooses the order of the pages and which ones only appear under Advanced. Dashboard and Settings always stay visible.
- **Dashboard shows problems first** — a node that does not answer, a relay that cannot receive or send, and images in quarantine appear at the top, followed by the state of the receiver, HL7 listener, relay and quarantine.

### Improved — [#191](https://github.com/bobvmierlo/PACSAdminTool/pull/191)

- **Compact search page** — the archive and common search fields take up less space, so results are in view right away. Study UID, extra tags and query level are behind "More fields", saved and recent searches are together, and Retrieve, Diagnose and DICOM tags appear once a study is selected.
- **Archive selection** — with a preset chosen, every page shows the node on one line; Change opens the fields.
- **Activity log** — shows only the newest line until you open it.

## v4.0.0 — 2026-12-26

### Fixed — [#190](https://github.com/bobvmierlo/PACSAdminTool/pull/190)

- C-FIND, C-MOVE, C-GET and C-STORE could report success while the PACS actually returned a failure.
- An HL7 message that was refused by the receiver (negative acknowledgement) was counted as sent.
- Private and extra tags in queries were not always read correctly.
- DICOMize ignored the TLS settings when sending.
- HL7 templates you made yourself could be lost during an update.

### New — [#190](https://github.com/bobvmierlo/PACSAdminTool/pull/190)

- **Import to Order** — find a study that is in the PACS without an order (in Sectra: "missing RIS"), retrieve it, link it to a worklist order and send it back as a new study. The original study is never changed. It also works with a study from a CD or folder. A patient mismatch or an incomplete retrieve must be confirmed first, and afterwards the PACS is asked whether it lists every image. Retrieving with C-MOVE requires the PACS to know this tool as a destination.
- **Monitoring** — regularly checks your AE presets with C-ECHO and watches for relay problems, and can send alerts through a webhook (for example Teams or Slack). It is off by default, alerts contain no patient data, and the server needs outbound HTTPS to send them.
- **Connection test** — fully tests one node, explains the result in plain language and saves a report you can share with the vendor.
- **Call as** — act as a different AE title when querying, retrieving or sending.
- **Saved HL7 messages** — HL7 messages now have fill-in fields, get a new control ID on every send, can be previewed, and can be saved together with their destination.
- **Check after de-identification** — the de-identified result is searched for the original name, numbers and UIDs. Matches in text are masked, and a file that still contains them is held back (in a relay pipeline it is put in quarantine).

### Improved — [#190](https://github.com/bobvmierlo/PACSAdminTool/pull/190)

- **Tamper-evident audit log** — audit records are now chained together, so a check reveals any record that was edited, inserted or removed. Include the new `audit_chain.json` file from your data folder in your backups; without it the audit log cannot be checked.
- **Clearer settings history** — changed settings are now recorded in the audit log with their old and new value, with secrets masked.

## v3.9.0 — 2026-12-22

### Improved — [#185](https://github.com/bobvmierlo/PACSAdminTool/pull/185)

- **Clearer port errors** — on Windows, when the DICOM Receiver or a relay pipeline cannot open its port, the error now names the program that is already using the port, says if the port is reserved by Windows, or gives a hint when the cause is unknown.
- **Web server port check** — the web server now checks its own port first. If the port is taken, it stops before starting the DICOM Receiver or relay pipelines, and the Windows service names the program that is holding the port.

### New — [#188](https://github.com/bobvmierlo/PACSAdminTool/pull/188)

- **Study Diagnosis** — a new tab that explains why a study does not transfer, export or forward completely. Start it with **Diagnose selected** on the C-FIND tab, or enter an archive and a Study UID or accession number.
- **Complete study overview** — lists the study by series and image, and shows the number of objects next to the number of frames.
- **Retrieve and check** — retrieves the study with C-GET or C-MOVE exactly as received, requests missing objects one by one to find out which ones fail and why, and checks every object for damaged or cut-off images, missing frames, unreadable data, wrong or duplicate identifiers and vendor-specific object types.
- **Receiver check** — optionally checks which object types and formats the intended receiver accepts, without sending any images.
- **Compare archives** — optionally compares the study with another archive, such as the original source.
- **Plain-language conclusion** — ends with a conclusion in English or Dutch, plus a text report and a CSV file. These contain no patient name or ID, but do contain the Study UID.
- To limit load on the archive, one diagnosis runs at a time and at most 500 missing objects are requested separately; the result says how many were skipped. Retrieved copies are deleted right after checking, and each run is recorded in the audit log.

## v3.8.0 — 2026-12-10

### New — [#184](https://github.com/bobvmierlo/PACSAdminTool/pull/184)

- **Run as a Windows service** — the web server can now be installed as a Windows service that starts automatically with Windows and restarts itself after a failure. Install it with `--install-service` (you are asked for administrator rights if needed) and remove it with `--uninstall-service`. Your data folder is kept when you remove it.
- **Settings carry over** — by default the service uses the data folder of the user who installed it, so your settings, accounts and key lists stay the same. Host, port, certificate and data folder options given at install time are remembered by the service.
- **Choose a data folder** — a new `--data-dir` option lets you choose where the app keeps its data.
- **Updates work with the service** — the built-in updater stops the service, installs the new version and starts the service again.
- When running as a service, start-up problems are reported to Windows and logged in the Event Viewer.

## v3.7.1 — 2026-11-30

### Improved — [#181](https://github.com/bobvmierlo/PACSAdminTool/pull/181)

- **One list of blackout rules** — the standard RSNA CTP rules and your own site rules now live together in one editable list, checked from top to bottom. The file stays compatible with CTP, and changes made to it by hand are picked up automatically. When you upgrade, your existing own rules are placed above the standard rules.
- **Rule manager** — the Pixel blackout rules card now lets you search and filter rules, switch individual rules on or off, change their order, and see which standard rules are still unchanged.
- **Rule editor** — edit a rule's name, category and note, build its condition step by step or type it as CTP text with instant checking, and type regions in or draw them on a sample image that also shows whether the rule matches.
- **Test a DICOM file** — the rule that matches a sample image is now highlighted in the list.
- **More options** — restore missing standard rules, reset to the standard rules, download the rules file, import a CTP pixel script, or edit all rules as text.
- **Clearer standard rule names** — the standard rules now have readable, unique names and categories.
- **Help** — a new help panel explains how matching works, the condition syntax and regions, in English and Dutch.
- Importing from RSNA CTP now adds pixel rules to the top of the list and skips rules that are already there.

### Breaking — [#181](https://github.com/bobvmierlo/PACSAdminTool/pull/181)

- The per-pipeline option "Use the built-in library" has been removed, as the standard rules are now part of the single rules list. To stop using a standard rule, switch it off in the list instead.

## v3.7.0 — 2026-11-29

### Fixed — [#180](https://github.com/bobvmierlo/PACSAdminTool/pull/180)

- Single-frame colour images, such as ultrasound, no longer show up as a thin 3-pixel strip in image previews.
- When a receiving system accepts an image but returns a warning, the image is now counted as sent instead of failed.

### New — [#180](https://github.com/bobvmierlo/PACSAdminTool/pull/180)

- **Anonymisation Relay** — a new tab with an always-on de-identification gateway. Send a study from your PACS to a relay pipeline and it is de-identified and sent back automatically, with nothing to download or upload. Received images are saved to disk first, so nothing is lost if the app restarts.
- **Filtering** — each pipeline can choose which images to pass on by modality or by a custom condition, and how to handle structured reports. Embedded PDF and CDA documents and vendor raw data are never forwarded.
- **Burned-in text blackout** — text burned into the image is blacked out using your own site rules plus the RSNA CTP rule library. Images that probably contain burned-in text but match no rule (for example ultrasound, screen captures and dose screens) are held in quarantine instead of being sent.
- **Header de-identification** — patient and study details are removed following the DICOM standard's de-identification profile, with options for safe private tags, patient characteristics, device and institution details, descriptions, and dates (removed, kept or shifted per patient). Resending a study gives the same new identifiers every time.
- **Pseudonymise or anonymise** — choose between study numbers kept in a key list (add patients by hand, import them from CSV, or assign them automatically) or a one-way code with no key list. A pipeline can be set to accept only patients registered in advance.
- **Patient lookup** — find the original patient from a study number, accession number or study identifier. Every lookup is logged, and each pipeline sets whether all users or only admins may look up patients.
- **Quarantine review** — drag over burned-in text in a quarantined image to create a blackout rule, then release it. Unregistered patients can be registered and released from the same list.
- **Key list maintenance** — admins can correct, delete and browse key list entries, with a warning when studies were already sent under that study number.
- **Import from RSNA CTP** — bring in an existing CTP setup from its configuration file and scripts, or from a ZIP of the CTP folder. A preview shows per pipeline what was taken over exactly, what was approximated and what is not supported. Nothing is saved until you confirm, and imported pipelines start disabled.
- Available in English and Dutch, with a new Help section.

## v3.6.4 — 2026-10-19

### Improved — [#177](https://github.com/bobvmierlo/PACSAdminTool/pull/177)

- **Character set details in worklist logs** — when debug logging is on, worklist query results now show each patient name as received and after decoding, along with the character set the worklist server declared. The log also warns when a response contains special characters but declares no character set, which helps track down garbled patient names.

## v3.6.3 — 2026-10-01

### Fixed — [#175](https://github.com/bobvmierlo/PACSAdminTool/pull/175)

- When the HL7 listener turns away a sender that is not on the allowlist, the rejection is now always recorded before the connection is closed. An error while recording a rejection can no longer stop the listener from accepting new connections.

### Improved — [#175](https://github.com/bobvmierlo/PACSAdminTool/pull/175)

- **Verified updates** — one-click updates of the Windows version now check the download against the checksum GitHub publishes for each release file. Releases no longer include separate `.sha256` files. If no valid checksum is available, you are still pointed to a manual update.

## v3.6.2 — 2026-10-01

### Fixed — [#174](https://github.com/bobvmierlo/PACSAdminTool/pull/174)

- The Docker container no longer stops right after starting with the error "No module named 'admin_cli'". This affected every start of the v3.6.1 Docker image.

## v3.6.0 — 2026-09-29

### Fixed — [#170](https://github.com/bobvmierlo/PACSAdminTool/pull/170)

- Starting the app a second time no longer launches a duplicate on the same port, which on Windows could send requests randomly to either copy. If the app is already running, your browser opens the existing one instead. If a different program is using the port, the app stops and tells you so.

### Fixed — [#171](https://github.com/bobvmierlo/PACSAdminTool/pull/171)

- The storage receiver no longer lets a sender use badly formed study or series identifiers to write files outside the receive folder.
- A receive folder can no longer point at the app's own data, such as user accounts, settings or logs. Only admins can choose a folder other than the default.

### New — [#171](https://github.com/bobvmierlo/PACSAdminTool/pull/171)

- **Sender allowlists** — you can limit which AE titles and which IP addresses or networks may send files to the storage receiver, and which addresses may send messages to the HL7 listener. Leave a list empty to keep accepting every sender, as before.

### Improved — [#171](https://github.com/bobvmierlo/PACSAdminTool/pull/171)

- **Telemetry removed** — the app no longer collects usage statistics, and the consent banner is gone. Any leftover telemetry setting is cleaned up automatically.

### Fixed — [#172](https://github.com/bobvmierlo/PACSAdminTool/pull/172)

- After signing in, the app now only redirects you to pages within the app. A crafted login link can no longer run script or send you to another site.

### New — [#172](https://github.com/bobvmierlo/PACSAdminTool/pull/172)

- **Idle timeout** — you are signed out after a period without activity, 30 minutes by default and adjustable in Settings → Security. The login page tells you when your session expired.
- **Session revocation** — changing a password or deleting a user signs that user out everywhere else straight away.
- **Audit log of patient data access** — searches, retrievals, opening received files and studies, and viewing HL7 history are now recorded, including who did it and which patients were involved. Audit logs are kept for 365 days by default and only admins can view them.
- **Log folder size limit** — the log folder is capped at 500 MB. Older app logs are cleaned up first, and the current audit log is never removed.
- **First-run setup code** — creating the first admin now requires a one-time code, which is shown in the console and log and saved in the data folder. Automated deployments can set it in advance.
- **Reverse proxy support** — a new setting tells the app it is running behind an HTTPS reverse proxy, so the audit log records the real client address and the sign-in cookie is secured. The README includes example setups.
- **Verified updates** — one-click updates of the Windows version are admin-only and are installed only when the download matches the checksum published with the release. Otherwise you are pointed to a manual update.

### Improved — [#172](https://github.com/bobvmierlo/PACSAdminTool/pull/172)

- **No patient data kept in the browser** — search history, sent HL7 history and remembered search fields are now stored per user on the server. Your existing history is moved over automatically.
- **More thorough pseudonymisation** — selected tags are now removed inside nested sequences as well. Removing private tags and generating new UIDs is now also the default when you use the API. The screen now states clearly that this is pseudonymisation, not guaranteed anonymisation.
- **Clearer DICOM TLS warning** — when no certificate authority is configured, the settings page notes that the other system's identity is not being verified.

### Breaking — [#172](https://github.com/bobvmierlo/PACSAdminTool/pull/172)

- A fresh install needs the setup code from the console, log or data folder before you can create the first admin.
- Everyone has to sign in again once after upgrading, because sessions from older versions are treated as expired.

## v3.5.1 — 2026-09-09

### Fixed — [#167](https://github.com/bobvmierlo/PACSAdminTool/pull/167)

- Opening a video study no longer fails with an "unsupported transfer syntax" error. Video instances now play instead of being handed to the image renderer.
- The still-image preview no longer shows a confusing decoding error for a video; it tells you the instance is a video that needs playing.
- When your browser can't play a clip, the message now says so and names the codec involved, instead of failing without explanation.

### New — [#167](https://github.com/bobvmierlo/PACSAdminTool/pull/167)

- **Video playback in the viewer** — video studies play in a built-in player, with previous and next controls when a series contains several clips, and you can seek and start watching before the whole clip has downloaded.
- **Video in the file preview** — the preview window plays video in place of the still image, and stops playback when you close it.
- **Broader format support** — MP4 and WebM play directly, while H.264, H.265 and MPEG-2 streams are converted for playback when ffmpeg is installed; if it isn't, the error tells you that's what's missing.

## v3.5.0 — 2026-09-08

### Fixed — [#166](https://github.com/bobvmierlo/PACSAdminTool/pull/166)

- Sending video objects to a PACS no longer fails with "No presentation context has been accepted by the peer". Video formats are now offered during connection setup, and when a send is refused the message explains that the receiving system doesn't accept that format.

### New — [#166](https://github.com/bobvmierlo/PACSAdminTool/pull/166)

- **Video support in DICOMize** — MP4 and MOV files are converted to proper DICOM video objects, with the codec (MPEG-2, MPEG-4 AVC/H.264 or HEVC/H.265) detected from the file and recorded correctly along with dimensions and frame count.
- **Retrieving video studies** — video instances can now be pulled back from a PACS, and the built-in storage receiver accepts all supported video formats.

## v3.4.1 — 2026-08-18

### Improved — [#161](https://github.com/bobvmierlo/PACSAdminTool/pull/161)

- **Coded values explained in the HL7 inspector** — coded fields and components now show what their code actually means right next to the value, so an order status of `SC` reads as "In process, scheduled" instead of leaving you to look it up.
- **Full value list in the detail pane** — selecting a coded element names the HL7 value table it belongs to, highlights the current code in the table's complete list of codes, and flags a value that isn't a valid code for that table. Around 5,000 codes across 394 tables are bundled with the app, so decoding works entirely offline.

## v3.4.0 — 2026-08-18

### New — [#160](https://github.com/bobvmierlo/PACSAdminTool/pull/160)

- **HL7 message inspector** — a new Inspect Message tab in the HL7 section breaks any pasted message down into a browsable tree of segments, fields, repetitions, components and sub-components, with standard HL7 addressing such as PID-5.1. Paste a message, pull one in from the Send tab, or load the built-in sample.
- **Field definitions while you inspect** — clicking any part of the message shows its official name, data type, cardinality, and both the raw and decoded value, with escape sequences translated for you. Definitions are bundled for HL7 versions 2.1 through 2.8.1 and are picked automatically from the message itself; unrecognised custom or Z-segments are still shown and clearly marked as unknown.
- **Structure check** — an analysis panel lists structural errors, warnings and notes found in the message, and the tree can be searched, expanded, or collapsed in one click. Everything runs offline, with no lookups outside the app.

### Improved — [#159](https://github.com/bobvmierlo/PACSAdminTool/pull/159)

- **Clearer anonymous usage signals** — when telemetry is enabled, the app now sends a periodic heartbeat (once a day) instead of only reporting at startup, so active installs and long-running servers are counted properly. Telemetry stays off entirely when you have disabled it.
- **Anonymous error reporting** — failures in DICOM, DICOMweb, HL7, storage-receiver and validation operations are now reported as counts by feature and error type only. Error messages are never sent, so hostnames, file paths and patient data cannot leak, and a telemetry problem can never interrupt the operation you were running.
- Usage events now include basic environment details (app version, deployment type, operating system, and language) to help prioritise fixes for the setups people actually use.

## v3.3.2 — 2026-07-23

### Improved — [#154](https://github.com/bobvmierlo/PACSAdminTool/pull/154)

- **Docker update hints** — when one-click updates aren't available, the update card now explains why (for example, the Docker socket isn't mounted or the app isn't running under Docker Compose) instead of silently showing only the manual instructions.

### Improved — [#155](https://github.com/bobvmierlo/PACSAdminTool/pull/155)

- The running version number now appears in the startup log messages for both the web server and desktop client, making it easier to confirm which version is running.

## v3.3.1 — 2026-07-23

Internal change — no release note (dependency updates only).

## v3.3.0 — 2026-07-17

### New — [#151](https://github.com/bobvmierlo/PACSAdminTool/pull/151)

- **One-click Docker update** — when running as a Docker Compose service with the host's Docker socket mounted, administrators get an "Update & Restart" button in the update banner and About tab that pulls the new image and restarts the app automatically, with the page reloading once the restart completes. Manual instructions remain available as a fallback.

## v3.2.1 — 2026-07-16

### New — [#150](https://github.com/bobvmierlo/PACSAdminTool/pull/150)

- **Requested Procedure ID in DICOMize** — you can now set a Requested Procedure ID when converting files, entered manually or auto-filled from Modality Worklist, C-FIND, and worklist selections, helping PACS systems match imported objects to the right study or order.

## v3.2.0 — 2026-07-16

### New — [#149](https://github.com/bobvmierlo/PACSAdminTool/pull/149)

- **C-FIND source in DICOMize** — a new C-FIND tab lets you query a PACS directly for studies (by patient name, ID, accession, or study date) and click a result to auto-fill the study details, useful for studies no longer on the worklist.
- **Change your own password** — a Change Password card in My Preferences lets you update your password after confirming your current one.
- **Admin password reset** — administrators can reset another user's password from the Users table without needing that user's current password.

## v3.1.0 — 2026-07-13

### New — [#146](https://github.com/bobvmierlo/PACSAdminTool/pull/146)

- **Job tracking for transfers** — retrieve and send operations (C-MOVE, C-GET, C-STORE) now run as tracked jobs whose progress survives page refreshes and dropped connections.
- **DICOM TLS support** — outgoing connections (echo, query, retrieve, send) and the Storage receiver can now use optional TLS encryption, with configurable client certificates and CA bundles.
- **Extra Return Tags for C-FIND** — a new field lets you request additional return tags in a query using DICOM keywords or `(gggg,eeee)` notation.
- **Configurable HL7 acknowledgements** — the HL7 listener can now be set to reply with AA, AE, or AR acknowledgement codes.

### Improved — [#146](https://github.com/bobvmierlo/PACSAdminTool/pull/146)

- **Per-level C-FIND queries** — queries now send only the return keys valid for the chosen level (Patient, Study, Series, or Image), following the DICOM standard.
- **Persistent HL7 message history** — received HL7 messages are now stored on the server, so history is kept across page refreshes and can be cleared on demand.

### Fixed — [#146](https://github.com/bobvmierlo/PACSAdminTool/pull/146)

- Operation logs and echo-test results are now private to each user, so concurrent users no longer see each other's activity.

## v3.0.0 (pre-release) — 2026-07-12

Implements the first code improvement from ROADMAP.md: the single ~7,500-line inline <script> block in web/static/index.html is split into 30 per-domain files under web/static/js/.

What changed
- One file per feature domain:
  core.js (i18n, toasts, dialogs, shared helpers), socket.js, tabs.js, settings.js, ae-selector.js, and one file per tab (cfind.js, cstore.js, dmwl.js, commit-iocm.js, hl7-templates.js, hl7-tools.js, scp-receiver.js, dicomweb.js, dicomize.js, anonymizer.js, inspector.js, sr-viewer.js, kos.js, uid-remap.js, dicomdir.js, validator.js, dashboard.js, logs.js, help.js, tag-modal.js, scp-stats.js, echo.js), plus updater.js and init.js.
- Plain <script> tags, loaded in the original source order — no build system, no ES modules, shared global scope is unchanged.
- The only reordering: init.js (the page-bootstrap IIFE, which defines nothing) now loads last, so every function exists before it runs.
- index.html: 11,204 → 3,746 lines (markup + CSS + 30 script tags).
- No backend, packaging, or behavior changes. The PyInstaller spec already bundles web/static/* recursively, so built executables pick up the new directory unchanged.

## v2.19.0 — 2026-07-12

### Fixed — [#142](https://github.com/bobvmierlo/PACSAdminTool/pull/142)

- Outgoing DICOM connections now time out instead of hanging indefinitely when a remote peer becomes unresponsive.
- SCP auto-purge now correctly removes files in Study/Series subdirectories — previously only top-level files were cleaned up.
- DICOM tag comparisons now detect changes inside nested sequences (e.g. ReferencedSeriesSequence).
- HL7 listener message history is now capped, preventing unbounded memory growth on long-running instances.

### New — [#142](https://github.com/bobvmierlo/PACSAdminTool/pull/142)

- **HTTPS support** — the web interface can now be served over TLS using the `--cert` and `--key` flags.
- **Login rate-limiting** — after 5 failed attempts within 15 minutes, further attempts are blocked for 60 seconds.
- **Hardened session cookies** — cookies now carry HttpOnly, SameSite=Lax, and Secure (when TLS is on) flags; sessions expire after 12 hours.
- **Anonymizer: remove private tags** — new option to strip all vendor-private DICOM tags from exported files.
- **Anonymizer: regenerate UIDs** — new option to generate fresh Study/Series/Instance UIDs, with consistent remapping across a batch.
- **Anonymizer: burned-in PHI warning** — files that likely contain burned-in patient data are flagged, with a warning summary included in the export ZIP.

## v2.18.1 — 2026-06-24

### Improved — [#139](https://github.com/bobvmierlo/PACSAdminTool/pull/139)

- **Docker image refresh** — the Docker image is now built on Python 3.13.

## v2.18 — 2026-06-24

Internal change — no release note (dependency updates and build tooling only).

## v2.17.6 — 2026-05-18

### New — [#133](https://github.com/bobvmierlo/PACSAdminTool/pull/133)

- **Calling AE Title for worklist queries** — the Worklist (DMWL) tab now has a dedicated Calling AE Title field, so worklist queries can identify themselves with a different AE title than the local receiver.

## v2.17.5 — 2026-05-07

### Fixed — [#131](https://github.com/bobvmierlo/PACSAdminTool/pull/131)

- Audit logs are now included in the automatic 7-day log cleanup, so they no longer accumulate indefinitely.

## v2.17.4 — 2026-05-06

Internal change — no release note (dependency updates only).

## v2.17.3 — 2026-05-01

### Improved — [#129](https://github.com/bobvmierlo/PACSAdminTool/pull/129)

- **ORM mapping help** — new "Default mapping" and "Available fields" buttons show exactly which HL7 fields map to which DICOM values, and which field names you can use in custom mappings.
- **Inspect HL7 in DICOMize** — new Inspect buttons let you open received ORM messages and outgoing ORU messages in a built-in HL7 inspector.

## v2.17.2 — 2026-05-01

### Fixed — [#128](https://github.com/bobvmierlo/PACSAdminTool/pull/128)

- The tag editor no longer crashes when opened in certain situations.
- Custom ORM field mappings with three-part specifications (e.g. PID.5.1) were silently ignored — they now work as documented.
- Study description and accession number are now taken from the correct ORM fields.

### Improved — [#128](https://github.com/bobvmierlo/PACSAdminTool/pull/128)

- When you start a retrieve while the local DICOM receiver is stopped, the app now offers to start it for you instead of failing silently.

## v2.17.1 — 2026-05-01

### Fixed — [#127](https://github.com/bobvmierlo/PACSAdminTool/pull/127)

- The DICOMize activity log no longer appears on unrelated tabs.
- Long filenames no longer overflow the inspector metadata panel.
- The worklist query inside the DICOMize source panel now returns results correctly.

### New — [#127](https://github.com/bobvmierlo/PACSAdminTool/pull/127)

- **Jump to Receiver after retrieve** — after a successful C-MOVE, the app automatically switches to the DICOM Receiver tab and refreshes the study tree.
- **Anonymize received series** — each received series now has an "Anonymize…" button that loads its files straight into the Anonymizer.
- **Retrieve study from PACS in Anonymizer** — search a PACS, pick a study, and pull it directly into the Anonymizer in one flow.

## v2.17.0 — 2026-04-29

### Improved — [#126](https://github.com/bobvmierlo/PACSAdminTool/pull/126)

- **DICOMize overhaul** — drag & drop uploads, folder upload, mixed file types in one batch, per-file progress, video frame-rate control, grouping multiple files into one series, a patient-data source switcher, ORM field mapping, metadata preview before conversion, duplicate detection, an ORU/IAN notification workflow, and fixed handling of special characters.

## v2.16.0 — 2026-04-14

### New — [#123](https://github.com/bobvmierlo/PACSAdminTool/pull/123)

- **C-FIND query presets** — save frequently used query parameter sets and reload them from a dropdown.
- **Configuration backup** — export the system configuration to a file and import it back, from the Settings tab.

## v2.15.6 — 2026-04-14

### Fixed — [#120](https://github.com/bobvmierlo/PACSAdminTool/pull/120)

- Regular users can once again save their own language and logging preferences — admin-only enforcement now applies per setting instead of blocking the whole Settings form.

## v2.15.5 — 2026-04-13

### Improved — [#119](https://github.com/bobvmierlo/PACSAdminTool/pull/119)

- **Admin-only system settings** — system-wide settings can now only be changed by administrators; regular users see them as read-only with a clear notice.

## v2.15.4 — 2026-04-13

### Fixed — [#118](https://github.com/bobvmierlo/PACSAdminTool/pull/118)

- Clicking "Edit tags…" in the DICOM Receiver no longer crashes the page.

### Improved — [#118](https://github.com/bobvmierlo/PACSAdminTool/pull/118)

- The Help section now explains the difference between admin and regular user roles.

## v2.15.3 — 2026-04-13

### Fixed — [#117](https://github.com/bobvmierlo/PACSAdminTool/pull/117)

- Deleting a study from the DICOM Receiver no longer fails due to a script error.

## v2.15.2 — 2026-04-13

### Improved — [#115](https://github.com/bobvmierlo/PACSAdminTool/pull/115)

- **Branded dialogs** — all native browser popups (alerts, confirmations, prompts) are replaced with custom in-app dialogs that match the application's look and dark mode.

## v2.15.1 — 2026-04-12

### New — [#114](https://github.com/bobvmierlo/PACSAdminTool/pull/114)

- **Inspect received HL7 messages** — received HL7 messages now have an Inspect button that opens them in the segment/field inspector.

## v2.15.0 — 2026-04-12

### New — [#112](https://github.com/bobvmierlo/PACSAdminTool/pull/112)

- **System DICOMweb presets** — administrators can manage shared DICOMweb server presets for all users.
- **HL7 inspector** — click any segment or field in an HL7 message to see its name, data type, and description.
- **Validator checklist** — the DICOM Validator now shows the full list of checks performed, including the ones that passed.
- **Dark mode toggle in header** — switch between light and dark mode directly from the page header.
- **DICOMweb health check** — the dashboard now tests DICOMweb server connectivity alongside DICOM echo tests.

## v2.14.0 — 2026-04-12

### New — [#111](https://github.com/bobvmierlo/PACSAdminTool/pull/111)

- **Advanced tabs toggle** — less-used tabs (Storage Commit, IOCM, KOS Creator, UID Remapper, DICOMweb) are hidden by default behind an "Advanced" button; each user chooses their own setting.
- **Personal presets** — DICOM and DICOMweb presets can now be saved either system-wide or as personal "My Presets", managed from a new "My Preferences" card in Settings.

### Fixed — [#111](https://github.com/bobvmierlo/PACSAdminTool/pull/111)

- DICOM and DICOMweb presets no longer show up in each other's dropdowns.

## v2.13.0 — 2026-04-11

### New — [#110](https://github.com/bobvmierlo/PACSAdminTool/pull/110)

- **DICOMweb tab** — query, upload, and download via QIDO-RS, STOW-RS, and WADO-RS.
- **DICOM Validator** — check files for missing or invalid required tags.
- **UID Remapper** — regenerate UIDs across a set of files with consistent remapping.
- **DICOM Diff** — compare two DICOM files side by side.
- **Edit tags on received files** — the DICOM Receiver gains an Edit Tags button; the Inspector tab is now called "Inspector & Editor".

## v2.12.1 — 2026-04-10

### Fixed — [#109](https://github.com/bobvmierlo/PACSAdminTool/pull/109)

- AE health indicator dots now update when the dashboard runs its batch echo test.

## v2.12.0 — 2026-04-10

### New — [#108](https://github.com/bobvmierlo/PACSAdminTool/pull/108)

- **Dark mode** — switchable in Settings.
- **Toast notifications** — pop-up alerts are replaced by unobtrusive toast messages.
- **Date and time pickers** — all date/time fields use proper calendar and clock pickers, with a From/To date range for C-FIND and "Today" quick-set buttons.
- **Keyboard shortcuts** — Enter submits the current tab's main action, Escape closes dialogs.
- **AE health dots** — connection health indicators next to preset selectors, updated by echo tests.
- **Copy buttons** — one-click copy on all UID fields.

### Improved — [#108](https://github.com/bobvmierlo/PACSAdminTool/pull/108)

- Search form fields are remembered between visits.
- Dates in query results are shown in a readable DD-MM-YYYY format.

### Fixed — [#108](https://github.com/bobvmierlo/PACSAdminTool/pull/108)

- The connection status indicator no longer resets when switching languages.

## v2.11.5 — 2026-04-09

Internal change — no release note (telemetry library compatibility fix).

## v2.11.4 — 2026-04-09

Internal change — no release note (telemetry library compatibility fix).

## v2.11.3 — 2026-04-09

### Improved — [#104](https://github.com/bobvmierlo/PACSAdminTool/pull/104)

- **Help tab refresh** — sections reordered to match the tab order, new Logs and About sections, and corrected content throughout.

## v2.11.2 — 2026-04-09

### Fixed — [#103](https://github.com/bobvmierlo/PACSAdminTool/pull/103)

- DICOMize presets now load correctly.
- Multi-frame videos created with DICOMize can now be sent to a PACS.
- Removed spurious warnings when converting files.

## v2.11.1 — 2026-04-09

Internal change — no release note (release workflow consolidation).

## v2.11.0 — 2026-04-09

### New — [#101](https://github.com/bobvmierlo/PACSAdminTool/pull/101)

- **DICOMize worklist integration** — fill patient and study details directly from a worklist entry when converting files.
- **Multi-frame video DICOM** — videos are converted into true multi-frame DICOM objects.

### Improved — [#101](https://github.com/bobvmierlo/PACSAdminTool/pull/101)

- The Structured Report viewer gains an About card, an SR type reference table, and a more prominent document title.

## v2.10.1 — 2026-04-09

Internal change — no release note (version bump only).

## v2.10 — 2026-04-09

### New — [#100](https://github.com/bobvmierlo/PACSAdminTool/pull/100)

- **DICOMize** — convert PDFs, images, and videos into DICOM files, ready to send to a PACS.
- **Structured Report viewer** — view DICOM Structured Reports as a readable tree.

### Improved — [#100](https://github.com/bobvmierlo/PACSAdminTool/pull/100)

- Tabs are arranged in a more logical order, and the Help tab covers the new features.

## v2.9.5 — 2026-04-08

Internal change — no release note (statistics workflows and dependency updates).

## v2.9.4 — 2026-04-06

Internal change — no release note (telemetry logging).

## v2.9.3 — 2026-04-06

Internal change — no release note (telemetry fix).

## v2.9.2 — 2026-04-06

Internal change — no release note (telemetry fix).

## v2.9.1 — 2026-04-06

Internal change — no release note (version bump only).

## v2.9.0 — 2026-04-06

### New — [#92](https://github.com/bobvmierlo/PACSAdminTool/pull/92)

- **Anonymous usage statistics** — the app now collects anonymous usage telemetry (hosted in the EU) to help guide development; it can be turned off in Settings.

## v2.8.0 — 2026-04-05

### Improved — [#91](https://github.com/bobvmierlo/PACSAdminTool/pull/91)

- **Complete translations** — added missing Dutch translations for the offline overlay, update dialogs, Logs tab, and tag editor.

## v2.7.7 — 2026-04-05

### Improved — [#90](https://github.com/bobvmierlo/PACSAdminTool/pull/90)

- Tabs are reordered into a more logical workflow sequence.

## v2.7.6 — 2026-04-04

### Fixed — [#89](https://github.com/bobvmierlo/PACSAdminTool/pull/89)

- The update-install overlay no longer reloads the page before the update has actually finished.

## v2.7.5.1 — 2026-04-04

Internal change — no release note (build workflow tweak).

## v2.7.5 — 2026-04-04

### Improved — [#88](https://github.com/bobvmierlo/PACSAdminTool/pull/88)

- **Smarter update notifications** — update messages now match how you run the app (Windows exe, Docker, or from source), with the right instructions for each.

## v2.7.4 — 2026-04-04

Internal change — no release note (version bump only).

## v2.7.3 — 2026-04-04

### Fixed — [#87](https://github.com/bobvmierlo/PACSAdminTool/pull/87)

- After installing an update, the page now reloads automatically once the app has restarted.

## v2.7.2.1 — 2026-04-04

Internal change — no release note (version bump only).

## v2.7.2 — 2026-04-04

### Fixed — [#86](https://github.com/bobvmierlo/PACSAdminTool/pull/86)

- Auto-update now works on Windows — the updater no longer trips over the running program file.

## v2.7.1 — 2026-04-04

### New — [#85](https://github.com/bobvmierlo/PACSAdminTool/pull/85)

- **Check for updates button** — manually check for a new version from the About tab.

### Fixed — [#85](https://github.com/bobvmierlo/PACSAdminTool/pull/85)

- The update checker now understands four-part version numbers.

## v2.7.0.1 — 2026-04-04

Internal change — no release note (version bump only).

## v2.7.0 — 2026-04-04

### New — [#84](https://github.com/bobvmierlo/PACSAdminTool/pull/84)

- **Update checker** — the app now checks for new releases and shows an in-app notification with one-click auto-update.

## v2.6.0 — 2026-04-04

### New — [#73](https://github.com/bobvmierlo/PACSAdminTool/pull/73)

- **Built-in DICOM image viewer** — view received series as a scrollable image stack directly in the browser.

### Fixed — [#73](https://github.com/bobvmierlo/PACSAdminTool/pull/73)

- Images in a series are now ordered by instance number instead of file date.

### Fixed — [#74](https://github.com/bobvmierlo/PACSAdminTool/pull/74)

- The received-studies list no longer intermittently fails to load.
- MRI images are no longer rejected by the DICOM receiver due to their transfer syntax.

### Fixed — [#75](https://github.com/bobvmierlo/PACSAdminTool/pull/75)

- Compressed DICOM images (e.g. JPEG-compressed) now display correctly in the viewer.

### New — [#76](https://github.com/bobvmierlo/PACSAdminTool/pull/76)

- **Log level filter** — filter the Logs tab by severity.

### Fixed — [#77](https://github.com/bobvmierlo/PACSAdminTool/pull/77)

- A single unreadable file no longer breaks the received-studies list; errors are now shown clearly.

### Fixed — [#78](https://github.com/bobvmierlo/PACSAdminTool/pull/78)

- Fixed a server error that could occur when loading DICOM data.

### New — [#81](https://github.com/bobvmierlo/PACSAdminTool/pull/81)

- **Measure tool and window/level presets** — measure distances and apply common window/level presets in the image viewer.

### New — [#83](https://github.com/bobvmierlo/PACSAdminTool/pull/83)

- **Remembered tab** — the app reopens on the tab you last used.

## v2.5.2 — 2026-04-04

### New — [#71](https://github.com/bobvmierlo/PACSAdminTool/pull/71)

- **Mobile-friendly layout** — the interface now adapts to phones and tablets, with a hamburger navigation menu.

### Fixed — [#72](https://github.com/bobvmierlo/PACSAdminTool/pull/72)

- Image viewer scaling and anonymizer profile layout issues on smaller screens.

## v2.5.1 — 2026-04-03

Internal change — no release note (version bump only).

## v2.5.0 — 2026-04-03

### New — [#67](https://github.com/bobvmierlo/PACSAdminTool/pull/67)

- **DICOM tag editor** — edit tags in the Inspector, then download the modified file or send it straight to a PACS.
- **Image preview for received files** — preview received DICOM images without leaving the receiver tab.
- **Custom anonymization profiles** — create and manage your own tag profiles alongside the built-in Basic and Full profiles.
- **Anonymize & Send** — anonymize files and send them to a remote system in one step.

### Improved — [#68](https://github.com/bobvmierlo/PACSAdminTool/pull/68)

- The image preview dialog is larger, shows patient/modality/date details, and gains brightness and contrast sliders.
- The anonymizer profile editor was overhauled — copy tags from an existing profile in one click.

### New — [#69](https://github.com/bobvmierlo/PACSAdminTool/pull/69)

- **Multi-frame stack viewer** — browse received studies as a study/series tree and scroll through multi-frame images.

## v2.4.1 — 2026-04-03

### New — [#66](https://github.com/bobvmierlo/PACSAdminTool/pull/66)

- **Connection-lost overlay** — the app clearly shows when the connection to the server is lost and recovers automatically.

### Fixed — [#66](https://github.com/bobvmierlo/PACSAdminTool/pull/66)

- The interactive API documentation page loads correctly again.

## v2.4.0 — 2026-04-02

### New — [#60](https://github.com/bobvmierlo/PACSAdminTool/pull/60)

- **Interactive API documentation** — the web API is now documented with a browsable OpenAPI (Swagger) page.

## v2.3.1 — 2026-04-02

### Improved — [#58](https://github.com/bobvmierlo/PACSAdminTool/pull/58)

- **Docker Hub availability** — Docker images are now published to Docker Hub in addition to GitHub Container Registry.

## v2.3.0 — 2026-04-01

### New — [#54](https://github.com/bobvmierlo/PACSAdminTool/pull/54)

- **Automatic cleanup of received files** — received DICOM files older than 24 hours are deleted automatically for privacy/GDPR hygiene.
- **Inspect and Delete for received files** — inspect or remove individual files directly from the DICOM Receiver files table.

## v2.2.0 — 2026-04-01

### New — [#47](https://github.com/bobvmierlo/PACSAdminTool/pull/47)

- **Dashboard** — an at-a-glance overview of configured systems and activity.
- **C-GET retrieval** — retrieve studies using C-GET in addition to C-MOVE.
- **Bulk C-FIND** — run queries for many patients or studies in one go.
- **DICOM inspector** — browse the full tag contents of any DICOM file.
- **Anonymizer** — strip patient-identifying data from DICOM files.
- **Receiver statistics** — see counts and volumes for received studies.

### New — [#51](https://github.com/bobvmierlo/PACSAdminTool/pull/51)

- **DICOMDIR generator** — upload files or a folder and download a ZIP with a generated DICOMDIR.

### Fixed — [#48](https://github.com/bobvmierlo/PACSAdminTool/pull/48)

- Storage commitment confirmations from remote systems are no longer rejected by the receiver.

### Improved — [#49](https://github.com/bobvmierlo/PACSAdminTool/pull/49)

- Storage commitment results now appear in the commitment activity log.

### Fixed — [#50](https://github.com/bobvmierlo/PACSAdminTool/pull/50)

- Storage commitment responses are now read reliably regardless of how the remote system formats them.

## v2.1.0 — 2026-03-31

### New — [#46](https://github.com/bobvmierlo/PACSAdminTool/pull/46)

- **Log viewer** — view application logs live from a new tab in the web UI.

## v2.0.1 — 2026-03-31

### Improved — [#37](https://github.com/bobvmierlo/PACSAdminTool/pull/37)

- Nested sequence tags in the tag detail popup are now collapsible, making large files easier to read.

## v2.0 — 2026-03-31

### New — [#36](https://github.com/bobvmierlo/PACSAdminTool/pull/36)

- **User accounts and login** — the web interface is now protected by a login, with user management for administrators.
- **Audit log** — user actions are recorded for accountability.
- **AE connection test** — test connectivity to a configured system with one button.
- **C-FIND CSV export and query history** — export query results to CSV and revisit recent queries.
- **Received files list** — see the files stored by the DICOM receiver.

### Improved — [#36](https://github.com/bobvmierlo/PACSAdminTool/pull/36)

- Security hardening of the web interface with stricter browser security headers.
