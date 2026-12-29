# OpenHangar — User Guide

---

## Who is OpenHangar for?

OpenHangar is a self-hosted aviation management platform — from a solo pilot wanting a personal logbook to a flying club managing a shared fleet.

| If you are… | OpenHangar can… |
|---|---|
| A solo pilot | Track your personal logbook, flight currency, and flight history |
| An aircraft owner | Manage your aircraft, maintenance schedules, documents, and costs |
| A flying club or flight school | Run a shared fleet with multi-user access and role-based permissions |

How the app behaves depends on two things: the **operating model** you choose when setting up your installation, and the **role** each person is assigned when invited.  Both are explained in the sections below.

![Landing page](screenshots/landing.png)

---

## Operating models

The operating model is chosen once during first-time setup and tells the app how to organise your data and which features to show.  You can change it later in **Configuration → Usage profile**.

| Model | Who it's for | Features enabled |
|---|---|---|
| **Sole pilot (logbook only)** | A pilot who wants a personal logbook without managing any aircraft | Pilot logbook only — no aircraft, maintenance, expenses, or fleet features |
| **Sole operator** | An individual who owns and manages one or more aircraft | Full aircraft management, maintenance tracking, expenses, documents; optional rental to others |
| **Shared ownership** | Two or more co-owners of one or more aircraft | As sole operator, plus co-owner accounts with shared access to the fleet |
| **Flight club** | A member-based flying club | Multi-user, shared fleet, club name branding, member management |
| **Flight school** | A training organisation | Multi-user, shared fleet, school name branding, instructor and student roles |

Changing the model only adjusts which features the interface shows — your existing data is never deleted.

Each person you then invite to your installation is assigned a **role** that controls what they can personally see and do, independently of the operating model.  See [Roles & access control](#roles--access-control) below.

---

## Key features

- **Fleet management** — model airframe, engines, props, and avionics; lightweight placeholders for quick onboarding; archive a retired aircraft without losing its history.
- **Maintenance tracking** — calendar and hours-based triggers with a clear green/yellow/red dashboard status; engine and propeller TBO and life-limited component tracking.
- **Flight logging** — one unified form that fills the aircraft and pilot logbooks together; counter pre-fill, photo proofs, fuel and oil tracking (an aircraft usually refuelled before the flight, or after it, can say so in its settings: that fuel line then comes first, and the logbook import uses it when a fuel quantity doesn't say), GPS-file autofill.
- **Pilot logbook** — EASA FCL.050 layout with passenger/night currency tracking, FSTD/simulator sessions, and bulk import from CSV or Excel.
  On a flight with two linked pilots, its landings count toward both pilots'
  currency and totals: a flight doesn't record who flew them, so check FCL.060
  (landings as sole manipulator) yourself on shared or instruction flights.
- **GPS tracks** — import GPX (also as written by cameras and phones, e.g. a GoPro's GPS exported with ExifTool — bad fixes while the GPS starts up are left out), KML, or Garmin CSV files; SkyDemon's GPX/KML exports work as they are, `.gpx.bin` name included; per-flight maps, a cumulative track view, and downloadable track images and animations. Each uploaded file — whether from a GPS import or attached in the flight form — is also kept unchanged (and included in backups), so it can be reprocessed later — the database only holds a simplified track. A flight's original file can be downloaded from its page, and all of an aircraft's (GPS import history page) or all of your own (My Flight Tracks page) as one zip; the configuration page shows how many are kept and their size. A flight can have several GPS files (for instance when the logger restarted in flight): they're combined into one track. A ground-only recording (engine running, never airborne) becomes the track of a logged ground entry, or — within 45 minutes before a departure or after an arrival at the same airfield, e.g. a taxi to the fuel station or customs — a taxi part of that flight's track, which never changes the flight's times; one further away (up to 3 hours, same day and airfield) is offered with those flights to choose from. Your own GPS import (any aircraft) does the same with your flights. A GPS file uploaded later on a saved flight (from its edit form) is added to its track the same way — as a taxi part when it's only ground movement — and never changes the flight's recorded data; the form shows the GPS times, should the flight's times need correcting by hand. The aircraft's flight log and your pilot logbook can be filtered by GPS track (with/without), date range and crew — handy to find the flights still missing a track. A flight's page lists its GPS files with their times; **Remove file** takes one off the flight (for whoever can edit the flight): its part of the track and map comes off, and the file is kept for 7 days in **Removed GPS files** (linked from the flight's page and the configuration page), where it can be restored with its part of the track, or sent back through the GPS import's review with **Import again** to link it to the right flight — after that it's deleted. Undoing a GPS import works the same way, and only removes what that import added. Deleting a flight (or the aircraft it's on) also sends its GPS files there, from where they go back to the archive if restored. Linking GPS data to a flight already in the logbook never changes its recorded times or date, and **Accept all best matches** on the review page links every segment that matches a logged flight in one go. The **Data checks** page (Configuration → Data checks, for admins and owners) then crosses each flight with its GPS track — airfields far from where the GPS took off or landed, a different date, a track well outside the logged times — and lets you correct the flight with the GPS value (a note on the flight keeps what the paper logbook says) or dismiss the difference. The GPS import's review page already shows such a difference on the segment about to be linked, with a box to correct it right away (never ticked for you, nor applied by Accept all best matches). It also lists counter gaps — a flight whose flight or engine counter doesn't start where the previous flight's ended — and two flights of one aircraft logged at overlapping times, to open and correct, or dismiss. An airfield not in the airfield list (a private strip) can't be measured against it, so a flight from there is compared with the aircraft's flight before: its track should start where that one's ended, and the two should name the same field. Better still, add it to the hangar's own airfields (**Configuration → Airfields**, for admins and owners: a code of 2 to 8 letters or digits, as written in the logbooks, a name and its position in decimal degrees; a code from the airfield list is refused, so a listed field can't be moved): flights to it are then checked like those to a listed field, and named from their GPS tracks. A flight whose logged landings differ from those its GPS track shows is listed too: the track counts full-stop landings and touch-and-goes (a short roll on the runway between two climbs — not a low pass or a go-around), measured against the airfield's published elevation, or off the airfield list where the same recording also stood on the ground. A track whose recording started or ended in flight, or imported before landings were counted, has no count and isn’t compared. An aircraft's page says so under its recent flights when its log has counter gaps, with a link to them. Below the list, **Record integrity** sums up each aircraft's logbook to show at a handoff or a sale: how many flights are logged and over which dates, how many have no counter reading to check, and every counter gap with how many hours it represents — the dismissed ones included, marked **Acknowledged**, since dismissing a gap doesn't account for its hours. Each aircraft's summary has a **Print** button: a page to print or save as a PDF, with the hangar's name, the date it was generated and what the figures mean. It's checked daily; a bell next to Configuration in the menu shows when there's something to review. Pilots see the same differences on their own flights — the hangar's aircraft and their standalone logbook entries alike — at the top of **My logbook**, with the same two buttons; counter gaps and overlapping flights stay on the owners' page.
- **Airworthiness** — track ADs, SIBs, ARC, and installed STCs per aircraft, with automatic daily sync from the EASA Safety Publications Tool.
- **Snag tracking** — log defects, flag grounding items, and see them fleet-wide before the next flight.
- **Reservations** — per-aircraft booking calendar with owner approval, conflict detection, and cost estimation (shown when rental is enabled).
- **Mass & balance** — per-aircraft envelope configuration and loaded CG calculation with a visual envelope chart.
- **Cost tracking** — expenses with receipt attachments, recurring fixed costs, and an operating-cost dashboard computing the true hourly (wet) rate.
- **Document management** — attach PDFs and photos to aircraft, components, pilots, and logbook entries; inline viewer; sensitive-document controls hide files from renter/viewer roles; Syncthing-friendly on-disk layout.
- **Share links** — passwordless read-only aircraft status pages with QR codes, for notice boards or your maintenance shop. Copy the link or download its QR code when you create it. You can set an expiry date or revoke the link later to block subsequent requests. Shared pages and photos are not stored in the browser HTTP cache; revocation cannot erase copies a recipient has already downloaded or saved.
- **Email notifications** — per-user preferences for maintenance, airworthiness, reservation, pilot-currency, and crew-confirmation alerts, plus weekly airworthiness and data-checks digests.
- **Progressive Web App** — installable on mobile; recently opened pages and a read-only copy of your aircraft and pilot logbooks stay readable offline.
- **Security** — role-based access with per-aircraft permissions, optional TOTP 2FA, and encrypted AES-256-GCM backups with built-in scheduling and retention (see [backup & restore guide](backup_restore.md)).
- **Multi-language** — English, French, Dutch, Swedish, German, Spanish; language selectable per user.

---

## Getting around

Once logged in, the **Dashboard** gives you a fleet overview: status badges per aircraft, recent flights, maintenance alerts, and pilot currency summary.

![Dashboard](screenshots/dashboard.png)

The navbar provides access to:

| Section | What you can do |
|---|---|
| **Dashboard** | Fleet overview, alerts, quick stats, and your pilot currency summary |
| **Aircraft** | Manage the fleet — components, flights, snags, documents, expenses, mass & balance, airworthiness, share links |
| **Log a flight** | Unified flight entry that fills the aircraft and pilot logbooks in one step |
| **Maintenance** | Fleet-wide maintenance overview and per-aircraft triggers |
| **Pilot** | Personal logbook, pilot profile & documents, logbook import |
| **Airfield passports** | Build and manage personal airfield collections with a selection map; view passports you own or have accepted membership in |
| **Configuration** | Users & permissions, notifications, data checks, the hangar's own airfields *(administrators and owners)*; backups, email, upgrades, map tiles, tenants *(administrators)* |

The per-aircraft booking calendar (**Reservations**) is reached from the
dashboard and aircraft pages when rental is enabled in your usage profile.

**On a phone**, the navbar above becomes a bottom tab bar (Dashboard,
Aircraft, Log a flight, Pilot) plus a menu (hamburger icon, top right) for
everything else. Pages with several toolbar actions collapse the less
common ones into a **More** menu, and a page's main action (Upload
document, Add item, …) follows as a round button in the bottom-right
corner so it stays within easy thumb reach. Wide tables — a calendar
grid, an aircraft's documents list — scroll horizontally within their own
card instead of the whole page; everything else reflows to fit the
screen.

---

## Key user flows

### First-time setup

1. An administrator creates the organisation and the first user account (owner).
2. Add aircraft — choose lightweight (registration only) or full model (airframe + engines + props + avionics).
3. Define maintenance triggers for each aircraft (date-based or hours-based), and optionally TBO / life limits on engine and propeller components.
4. Start logging flights.

The fleet is visible at a glance on the **Aircraft** page:

![Aircraft list](screenshots/aircraft_list.png)

Each aircraft has a detail page showing current status, components, recent flights, and documents:

![Aircraft detail](screenshots/aircraft_detail.png)

### Logging a flight

1. Click **Log a flight** in the navbar.
2. Check the pre-filled counter start values and enter the end values (flight and engine time counters); attach a photo of the instruments — OpenHangar then offers the time it was taken (in UTC) and the airfield it was taken at as arrival (or, for a pre-flight photo, departure) suggestions to use or ignore; with the logbook reader set up (see "Updating logbooks from photos"), a photo of a counter also offers the value it reads, to use after checking it against the counter — or upload a GPS file to autofill times and route. Photos are stored without their metadata (GPS position included).
3. Save — the system updates component totals and re-evaluates all maintenance triggers automatically. If you were flying, the same form creates the matching entry in your personal pilot logbook.

![Log a flight form](screenshots/flight_form.png)

The **Aircraft logbook** shows all flight entries for a specific aircraft (journey log):

![Aircraft logbook](screenshots/aircraft_logbook.png)

The **Pilot logbook** view shows your personal flight history with EASA FCL.050 column mapping:

![Pilot logbook](screenshots/pilot_logbook.png)

#### Flights with another pilot on board

The **PIC / Commander** and **Second crew** fields on the *Log a flight* form suggest the pilots of your organisation as you type, and still accept any other name. When you pick a colleague who has an OpenHangar account, they are asked to confirm the flight in their own logbook:

1. They receive an e-mail (they can switch this off under **Configuration → Notifications** — *Flight crew confirmation request*).
2. The flight appears under **Flights waiting for your confirmation** on their dashboard and pilot logbook, and a badge shows on the **Pilot** menu item.
3. **Confirm** adds the flight to their pilot logbook, with their function time (PIC, instructor, co-pilot or dual) taken from their role on the flight. **Decline** leaves only their name on your entry.

Until they confirm, the flight does not count towards their hours or currency. Changing or removing their name before they answer withdraws the request. You get an e-mail when they confirm or decline (*Flight crew confirmation answered*).

Once confirmed, the flight's details — date, route, times, landings, night and instrument time, remarks — are **shared**, and only the pilot who logged it edits them; the other pilot is e-mailed a summary of what changed (*Shared flight changed*). Each pilot keeps **their own part** of the flight: their name, role, function time and a personal remark. Open it with the *My part of this flight* button (person icon) in the pilot logbook or on the entry's detail page; changing it never affects the other pilot. If you are not the pilot who logged the flight and a shared detail is wrong, use **Suggest a correction** on that same page: the logger sees it under *Suggested corrections to your flights* on their dashboard and logbook (and by e-mail) and can accept it — applying it for both of you — or reject it. On a flight in a managed aircraft, times and flight time follow the aircraft's counters, so ask the logger to correct those directly.

It also works the other way round. If you log a flight on one of your organisation's aircraft and the *Possible duplicate detected* warning shows that someone else already logged it with you on board, click **Ask to be added to this flight** instead of *Create anyway*. The pilot who logged it sees your request under *Pilots asking to be added to your flights* (and by e-mail) and approves or declines it; once approved the flight is in your logbook with your role and function time.

Removing a shared flight only ever removes it **for you**: if the other pilot also has it in their logbook, deleting it from your logbook just takes you off the flight and leaves their entry untouched. Likewise, deleting a flight from an aircraft's logbook, undoing an aircraft or GPS import, or deleting an aircraft never deletes pilots' hours — flights that are in someone's pilot logbook are removed from the aircraft's log but stay in that logbook as a flight on another aircraft, with the registration and type kept.

The **Mass & balance** page lets you record and verify CG position before a flight:

![Mass & balance calculation](screenshots/wb_calc.png)

### Opening a file on desktop

In the installed OpenHangar app on desktop Chrome or Edge, use your file
manager's **Open with → OpenHangar** menu for a supported GPS log, PDF,
spreadsheet, or logbook photo. Select a destination, then review and submit
the upload form. A CSV can be a GPS log or a spreadsheet, so select the
import that matches its contents. Sign in first, and reopen the file if the
app asks you to sign in.

### Sharing a file or link to OpenHangar

Once OpenHangar is installed as an app on an Android phone (in Chrome: **Install app** or **Add to Home screen**), it appears in the phone's **Share** menu. Share a PDF or photo to it, from your e-mail, files or camera, and OpenHangar asks what it is — only the choices your role allows:

- **Aircraft document**: saved at once in the aircraft's documents (several files can be shared together).
- **Expense receipt**: opens the new-expense form of the aircraft you pick, with the file attached as its receipt.
- **Maintenance record**: opens the aircraft's maintenance list; press the tick on the item you serviced, and the file is saved with the aircraft's maintenance documents when you save the service record.
- **Flight photo**: opens the new-flight form with the photo attached; choose which photo it is (flight counter, engine counter or fuel, before or after the flight).

Share a **link** instead — an Instagram reel, a YouTube video or a web page about a place you'd like to fly to — and OpenHangar opens a **new place** with the link filled in and a title suggested from the shared text, in your default collection. Tracking parameters are removed from the link, and OpenHangar never opens it itself. Add the location now or later (address search, the map, or coordinates), or just press Save to keep the link and locate it another day. This also works for Personal accounts.

Nothing is saved until you save the form, and the form's **Shared file** box can be unticked to leave the file out; a file you choose on the form yourself takes its place. **Cancel** on the share page, or **Discard** on the maintenance list, drops the shared file; one left unused is deleted after a day. iPhone browsers don't let web apps receive shares: upload the file from the form instead, or copy the link and paste it into a new place's **Website** field.

### Working offline

OpenHangar needs a connection to save anything, but you can still **read** while offline. Pages you opened while online stay available (online too, they open instantly from the copy saved on your device and refresh in the background), and each logbook you open online is also saved on your device as a read-only copy — there is no "go offline" button to remember. If you then lose connectivity (no signal on an airfield, a hangar with poor reception), open **Offline logbook** from an aircraft's logbook page or from your Pilot logbook page to read the whole logbook: every flight, not only the pages you had opened. The page says when its copy was saved; it is refreshed each time you open that logbook online.

Your offline pilot logbook shows all your flights: in fleet aircraft, in other aircraft, and FSTD/simulator sessions. On a flight shared with another pilot, it shows only your own function hours and remarks, as the online logbook does.

Forms can't be saved offline: a form you fill in while offline shows a plain "you're offline" message instead of failing silently, so reconnect and submit it again. Firefox in a regular browser tab works fine; installing OpenHangar as an app is optional and only changes how it looks, not what works offline. A browser profile set to permanently private browsing (e.g. Firefox's "Always use private browsing mode") disables offline access entirely, since browsers block Service Workers outright in that mode — use a regular profile if you need offline access. Offline copies live unencrypted in the browser's local storage, so avoid reading logbooks offline on a shared or public device.

### Calculating paper pilot logbook totals

Open **Paper logbook totals** from your pilot logbook. Set the number of
lines in your paper book and select a first entry. For a partial page or a
different page break, also select its last entry. Review the listed flights
before copying **Brought forward**, **Total this page**, and **Carried
forward**. An imported opening balance counts toward brought-forward totals
and takes up no lines on the page. Changing a flight's date can change which
entries fall on a page. Filters on the main logbook list have no effect.

### Importing an existing pilot logbook

If you have a previous logbook in a spreadsheet (CSV or Excel), OpenHangar can import it in a few steps:

1. Navigate to **Pilot → Import logbook**.
2. Upload your CSV or Excel file.

![Pilot logbook import — upload step](screenshots/pilot_logbook_import_upload.png)

3. Map each column in your file to the corresponding OpenHangar logbook field using the dropdown selectors.  OpenHangar remembers the mapping the next time you upload a file with the same structure, and pre-fills the dropdowns automatically with a notice "recognised from a previous import — please verify".
4. *(Optional)* If your file does not cover your full flying history, check **"I already had hours before this file starts"** and enter cumulative totals for each time category.  OpenHangar will create a single synthetic "Opening balance" entry dated one day before the earliest imported row.
5. Review the import summary: rows imported, subtotal rows skipped, and any rows that could not be parsed (with the reason).  Click **Confirm** to save.

Sub-total rows (rows where the date cell contains "TOTAL", is blank, or contains a running sum) are detected and skipped automatically — they do not need to be removed from the file beforehand.

A cell containing the literal text `[empty]` (a common transcription convention for "deliberately left blank on paper") is read as a blank cell, in both the pilot and the aircraft logbook import.

When a flight in your file is already in a managed aircraft's logbook (for example from an aircraft logbook import), the two are merged into one flight instead of being logged twice — matched on the route and the block/takeoff times. A flight cancelled after engine start, with no takeoff, is matched too: same day and airfield, no landings, zero airborne time in the aircraft log, and your logged block time equal (±0.1 h) to the engine counter difference. Re-importing either file afterwards adds nothing.

#### Import history and rollback

Every import is recorded on the **Pilot → Import history** page.  If you imported incorrect data, click **Delete this import** to remove all entries that belong to that batch in one operation — your manually-entered entries are never affected. An imported flight that another pilot has since confirmed in their own logbook stays there; it is only removed from yours.

![Pilot logbook import history](screenshots/pilot_logbook_import_history.png)

### Importing GPS tracks

There is one GPS import, with two ways in:

- **Import GPS** on an aircraft's page or logbook — every file is for that aircraft.
- **Import GPS** on your pilot logbook — choose **All for one aircraft**, or
  **Aircraft-agnostic** when you flew several aircraft, and pick the aircraft
  per flight on the review (one of the hangar's, or another aircraft, for your
  pilot logbook only).

Both lead to the same review page, where nothing is saved until you confirm.
Say there what your role was (pilot in command or dual; from an aircraft's
import also "not flying", which adds nothing to your pilot logbook).
Each detected flight shows its date, times, airfields — named from the
airfield list and the hangar's own airfields (**Configuration → Airfields**) —
and landings, touch-and-goes included. Link it to a flight already in the log
(its times and date never change), create a new flight, or skip it. On the
review page you can also:

- **Split recording** — cut a recording at a UTC time when it holds two
  flights, and link each half to its own flight.
- **Undo GPS link** — take back a segment you just linked and choose again;
  the flight and any crew changes stay in the logbook.
- **Accept all best matches** — link every segment that matches a logged flight
  in one go.

Remarks typed on the review never replace the notes of a flight already in the
log: they only fill them in when it has none. Durations are rounded to the
nearest tenth of an hour, with halfway values rounded up — as in manual
entries, spreadsheet imports and logbook-photo reviews.

A file taken off a flight (or by undoing an import) waits 7 days in
**Removed GPS files**; **Import again** sends it back through this review —
into its original import, your pilot logbook, or another aircraft's.

---

### Logging several flights at once

To type in a run of flights, for example a few lines of a paper logbook, use
**Log several flights at once** on your pilot logbook or an aircraft's flights
(on a large screen). It is a compact grid, one flight per line, with the
columns of the airframe and pilot logbooks side by side.

- **Values carry down.** The date, registration and pilot carry down to the
  next line until you change them. Each destination becomes the next
  departure, and each counter's end becomes the next line's start. The
  first line starts from the aircraft's latest saved flight.
- **The page grows.** Start typing in the last line and a new one appears
  below it. Enter and the up and down arrows move between lines.
- **One aircraft or several.** A registration of the fleet makes a flight
  in that aircraft's logbook. Any other registration goes only into your
  own pilot logbook. Change the registration where the aircraft changes,
  and the lines below follow.
- **Your role.** **Me** says whether the flight goes in your logbook: as
  PIC, as dual, or not at all (**—**, another pilot's flight). Typing
  another pilot's name sets it to **—**.
- **Times and counters complete each other.** For the flight counter
  (takeoff and landing) and the engine counter (off and on): with the start
  counter and both times, the end counter is worked out; with both counters
  and the start time, the end time is. Durations too. Worked-out values are
  in italics and follow every change, down to the next lines (a calculated
  end is the next line's start). A value you type is never changed: type
  over a worked-out value to keep yours, clear it to have it worked out
  again.
- **Checks.** When clock times and counters disagree by more than 0.2 h, or
  a counter ends below where it starts, the times and counters turn red. Once you leave a line, its missing values turn
  amber. They never stop the save: if some weren't shown yet, the first
  click on Save shows them and the second saves, to be completed later. Only a value that can't be read
  (a time like 25:70) stops the save.
- **Helpers.** From and To suggest airfields as you type (code or name).
  Dates can be typed as 13/11, 13.11.25 or 2025-11-13, or picked with the
  calendar in the cell (Alt+Down). Fuel left takes litres or a fraction of
  the tanks, like 3/8 (rounded to the nearest 5 L). Notes take one line of
  comments.

---

### Updating logbooks from photos

Flights written in a paper logbook — the aircraft's airframe logbook, your
pilot logbook, or both — can be added to OpenHangar from photos of the
latest pages, instead of typing them in.

1. On your pilot logbook or an aircraft's flights, click **Update from
   photos**.
2. Add photos of the pages: one photo of the open logbook, or the left and
   right pages separately. Add both logbooks at once if you like — they are
   then read together. For the airframe logbook, choose the aircraft.
   Flown a few pages since the last update? Open **More pages of this
   logbook** and add up to four spreads, in the order they were written:
   each is read continuing where the previous one ends, and all are
   reviewed together.
3. Save. The photos wait as a **pending update** (**Pilot → Logbook
   photos**) that you can review later, on any device — snap them at the
   airfield, review them at home.

**Taking a good photo:** hold the phone straight above the page, keep the
whole page in the picture (including its margins), lay the logbook on a
plain background, keep it out of direct sunlight, and hold still. A photo
that can't be read reliably asks for a new one rather than guessing.

#### Reading and reviewing

When your instance has the logbook reader enabled (see the self-hosting
guide), the photos are read in the background — this takes a few minutes;
reload the update's page to see the result. The reading runs on your own
server: no photo is sent anywhere else.

If the reader can't find the page in a photo (or finds the wrong outline),
you don't have to retake it: **Place the page corners**, under each photo,
shows the photo with four handles per page — eight on a photo of the whole
spread, blue for the left page and orange for the right one. Drag each
handle onto a corner of the page's printed table; a magnifier shows the
spot under your finger, and a preview shows the page straightened from the
corners (its rows level, its columns upright when they are right). The
arrow keys move the handle in focus, finely, or five times faster with
Shift. **Save and read again** reads the photos again from these corners;
**Let the reader find the pages again** forgets them.

Once the flights of an update are saved, its original photos are kept for
6 months (your server's administrator can change this), then only the
straightened pages: the update's page says until when.

The review is laid out like the paper pages: each value sits under the
photo of its own cell, so you can check it at a glance, and values that
were hard to read are highlighted. Rows fall into three groups:

- **New flights**: not in OpenHangar yet. Correct any value, or untick a
  row to leave it out.
- **Recorded flights the photos can complete**: the flight exists, but the
  page has values it lacks (for example your block times for a flight
  entered from the aircraft's logbook). Tick the values to add —
  hard-to-read ones start unticked. Where the photo says something
  different from what is recorded, it is shown, but the recorded value is
  never changed.
- **Already recorded**: listed briefly, nothing to do.

When both logbooks were photographed, each corrects the other: a flight in
both is shown as one row — the aircraft logbook's values, then yours — and
saved as **one flight**, with the counters from the aircraft's logbook and
your block and function times, with you as its pilot. A flight in only one
book stays on its own: another pilot's flight only appears in the aircraft's
logbook; a flight on another aircraft only in yours (it is saved in your
logbook like an imported entry).

On a large screen, **Show as a grid** shows the same reading in the grid of
[Logging several flights at once](#logging-several-flights-at-once): one
line per paper line, in the order of the page, with the photo of that line
underneath — the closest to the paper logbook. New flights can be corrected
there, or unticked to leave them out, and the grid's helpers work as when
typing flights (carried values, counters and times worked out and checked).
Recorded flights are locked (shown with a padlock): only the values they
lack can be added, and a value the photo reads differently keeps the
recorded one (point at it to see what the photo says). Hard-to-read values
have a dotted frame. An empty line at the bottom takes a flight the photos
missed. **Show as the review page** goes back; both save the same way.

Nothing is saved until you press **Save these flights**. Counters of new
airframe rows continue from the row above, and a value that doesn't fit
(a date, a time, a counter lower than the previous row's) is pointed out
before anything is saved. **Discard these photos** removes the update and
its photos.

#### Logbook archive

**Logbook photos → Logbook archive** keeps a scanned copy of each paper
logbook, built from the photos of its pages: your own pilot logbook (only
you see it) and the airframe logbook of each aircraft you can access (with
the pages every pilot photographed). **Download PDF** puts all of a
logbook's pages into one PDF, in the order they were taken, the left page
before the right one. Photos you discard leave the archive. A page
photographed again as it filled up appears once, from its latest photo:
the logbook reader recognises it by the same first flight. When the logbook
reader has read a photo, the PDF shows the page as the reader straightened
and cleaned it, else the photo as taken: cropped to the paper, perspective
corrected, upright, flattened where it bulged near the spine, and with a
finger holding the page open painted over. A finger over handwriting hides
it in the photo too, so keep fingers on the margin.

---

### Airfield passports

Open **Airfield passports → Create passport**. Name the passport and optionally
limit its dates, then choose countries/regions, search by name or code, paste
codes, or add a missing airfield. Check the selected list and map, choose
**Review passport**, then save. You can also preview a public list URL or the
Landegutscheinheft publisher source in the builder, then merge or replace the
selection. Imported replacements keep saved visit/photo targets. Source URLs and
retrieval dates are retained as provenance; publisher descriptions are not imported.
Unreleased or unsupported sources offer a pasted-code fallback. Unknown codes require correction or explicit
removal. Military/ULM classification can remain unknown or be entered manually.

Friends with Personal accounts can build their own passports and prepare
a linked next edition too. A friend who flies can also keep a personal pilot
logbook on the same account (**Start my pilot logbook** on the passports page):
their logged arrivals then fill their passports automatically. It holds only
their own flights and gives no access to your aircraft, reservations,
maintenance or other pilots' logbooks. By default an administrator enables it
from the user list; under **Configuration**, you can let account holders start
it themselves. Their military/ULM labels apply to their own passport;
public airfield details do not reveal another collection’s private corrections.

Only the owner can edit, archive, reopen or delete a passport. Editing previews
changes to your completion; removing an airfield with saved visits or stamp photos
requires confirmation. Deleting a passport keeps your flight logbook. The builder
supports normal forms without JavaScript and keeps its draft on the server for
two hours.

On **Airfield passports**, choose **Export my passport data** to download a ZIP
with your records and stamp photos for this organisation. It includes your
retained evidence after withdrawal, without exposing the group’s later private
changes. Missing photo files are marked in the export. Other friends’ private
evidence is excluded, including when you own the group.

A group airfield’s **Group airfield discussion** is visible to active members of
that group, including friends who join later. Ask a question before visiting,
share flying tips or recommend somewhere nearby. An optional experience date
helps others judge how current your advice is. The conversation continues across
editions, independently of the visit years selected on the map. Private visit
and flight notes are never copied into it. These are personal experiences;
check current official airfield publications before flying.

Authors can edit or delete their comments; the group owner can remove them but
cannot rewrite another person’s words. Leaving the group ends your access while
keeping your comments visible to its members. Deleting your account removes your
comments. Your personal data export includes your own comments only.

Open a manual visit’s **Edit manual visit** form to correct its date or note,
or change its supporting flight. Removing that link keeps the visit as an
independent manual entry; editing the visit never changes the flight itself.
Archived editions stay read-only.

Choose **Print passport** for a paper copy or a PDF saved through your browser.
The preview shows your own completion and first visit dates. Tick any of your
stamp photos you want to include, then update the preview. Photos are omitted
by default and do not count as visits. Private flight/visit notes and other
participants’ photos stay out. The selection form also works without JavaScript;
use the browser’s Print command in that case.

Use **Download GPX waypoints** or **Download KML waypoints** to take open,
unvisited destinations into a navigation or mapping app. The download follows
your current edition filters or the results in **Where next?**. Airfields without
usable coordinates are listed separately and omitted. Files contain names,
codes and coordinates, without flight tracks, visit notes or friends’ details.

Your own logbook arrivals fill the passport automatically; dates, crew membership
and edits are checked live. Arrivals are assumed full-stop: open an airfield to
exclude a touch-and-go or low approach. You can also record a dated manual visit,
optionally linked to your own flight, and upload a private stamp photo. On a
phone, **Record a visit** on the passport page is the quickest way: choose the
airfield and date, add a note if you like, and save — or pick a photo taken there
and OpenHangar suggests the airfield and date from it (the photo is only read, not
saved). Photos do not earn credit. When a flight's GPS track shows a stop at a
passport airfield between two legs (a full-stop landing on a flight logged as one
entry), that airfield's page suggests it with the evidence — time on the ground,
slowest speed, distance — and **Confirm this stop** records it; nothing counts until
you confirm.
On a group passport you can share a photo with the edition's other participants
(**Share with this group**) and stop sharing at any time; uploading a new photo
makes it private again. The default map gives every visited field equal weight;
**Show visit frequency** sizes markers by recorded visit counts. Closed
unvisited fields remain visible but are excluded from the achievable total.

![Airfield passport progress map](screenshots/passport_detail.png)

![Record a visit — the quick form for a phone](screenshots/passport_record_visit.png)

Use **Where next?** (in the **Explore** menu, or from a passport's page) to find
open unvisited fields within a distance or still-air time limit, across all your
active passports or the ones you tick, and the airfields linked to your places
(**Search in** places, passports or both). Both visit-history filters are checked
by default. Untick either filter to include places you have visited or airfields
where you have landed. Each airfield is listed once with all its reasons — "Not yet
stamped in *Belgian passport 2026*", "4.0 km from *Pairi Daiza* (taxi)" — and at
equal distance the airfields with more reasons come first. Places with no
airfield yet are counted, so you can link one. You can narrow places to one tag.
Closed airfields never appear. The
map shows the places and lines to the airfields that serve them. Opened from a
passport, Where next? searches that passport; from a place, that place. The
reference airfield defaults to the selected aircraft's home, then your pilot
home, then your latest logged arrival. Enter a code directly, choose an
autocomplete suggestion, or use a quick pick when several defaults are
available. You can save home airfields and aircraft cruise speeds, or use
session-only inputs. The last distance or cruise speed and duration are
remembered for the browser session.

Link successive editions to revisit earlier lists or combine their maps, with
newest/oldest visit colours and optional frequency weighting. In a group, frequency
counts your own visits unless you choose the whole group or one participant under
**Count visits by**. Your own voucher
allowances stay separate from your friends’ balances.

Linked group editions also show a comparison of the airfields added/removed,
coverage by anyone and everyone, and each sharing participant's progress. Every
edition has its own percentage and closure adjustment. Including earlier
read-only history adds only the visits shared with you; it does not join that
edition or give you its stamps or vouchers.

To invite existing account holders, enable **Group visit sharing**, then open
**Invite friends** on the passport and copy its invitation link. Friends choose a
group display name and sharing consent, then sign in and join that edition. A
signed-in friend simply selects **Join this passport**. You can replace, expire or
disable the link without removing existing participants.

A shared edition shows **Group progress**: airfields visited by anyone and by
everyone, and a leaderboard of each participant's coverage, all measured against
the same airfields (open ones, plus closed ones someone visited). Use **Show
airfields** and **Visited by participant** to narrow the map and list; your own
progress and marker styles stay yours. See [the passport guide](airfield_passports.md#group-progress-and-filters).

![A group passport as a friend with a Personal account sees it: own visits, friends' visits and unvisited airfields](screenshots/passport_group.png)

A friend without an account selects **Create an account and join this passport**,
chooses a password and verifies the code sent to their email. They then complete
any required authenticator setup and open their own map. Their new account can
record passport visits and manage its own security; it has no fleet role. The
instance needs working SMTP settings for verification emails. See
[the passport guide](airfield_passports.md).

![Where next? — unvisited airfields near the home airfield](screenshots/passport_where_next.png)

![Where next? — Places and a group passport searched together](screenshots/explore_where_next.png)

### Places

**Explore → Places** collects places worth flying to — a town, a theme park, a
restaurant, a viewpoint — as pins on a map. Places have nothing to do with the
aircraft: every account has them, Personal accounts and viewers included.

- **Collections:** your own **My places**, plus any number of collections you
  share with chosen users of the instance ("Our places", "Club fly-outs"…).
  Members are editors or readers; what you can do with a place depends only on
  the collection, never on your role — administrators included, they see only
  the collections shared with them. You can delete My places like any other
  collection you own; it comes back only if you have no collection left.
- **Adding a place:** drop a pin on the map, paste coordinates or a map link,
  search an address, or just save a link (from a phone share, see below) and add
  its location later. Tags, a photo, an address and a website are optional; a
  photo taken with a phone offers where it was taken as the place's pin.
- **List and map** of one or all collections, filtered by tag, visited or not,
  archived, or still to locate; places without a location stay in the list but
  not on the map.
- **Visits:** on a place's page, **I was here** records your visit (today, or
  another past date, with a short note); you can correct or remove only your own.
  The page shows who visited when ("Last visited 3 May 2026 by Anna and you").
  After you log a flight that landed at an airfield linked to one of your
  places, the flight list and your logbook offer "You landed at EBXX, 4 km
  from *Pairi Daiza* — record a visit?": one click records it with the
  flight, or **No, thanks** hides it. Nothing is recorded by itself, and the
  second pilot of the flight gets the same offer.
- **Downloads:** the places of the list as filtered, as GPX or KML waypoints
  (names and coordinates only). Your personal data export (on the airfield
  passports page) also holds the places you own, their tags and photos, your
  own visits, and the collections you belong to — not other members' places.

![Places — shared collection map, filters and saved links](screenshots/places_list.png)

![Add a place — save a link and add its location later](screenshots/place_form.png)

![Place details — linked airfield, directions and visit history](screenshots/place_detail.png)

### Personal minimums

Alongside the legal limits, most pilots fly to a stricter set of **personal minimums** — self-imposed limits on wind, weather, and other conditions that guide go/no-go decisions. OpenHangar keeps this document next to your logbook instead of on a piece of paper:

1. From **Pilot → Personal minimums**, start from a **blank**, **light**, or **full** template — each is just a starting structure of sections and items, all editable and removable afterwards.
2. Fill in your own values, optionally tagging an item with a semantic meaning (e.g. "days since last flight") so OpenHangar can compute it automatically from your logbook and warn you when you're outside your own comfort zone.
3. **Publish** when ready — this stamps the revision with today's date and your current total flight hours, and supersedes the previously active revision (kept, read-only, in your history, so you can see how your minimums evolved with experience).

![Personal minimums](screenshots/personal_minimums.png)

Minimums are never edited on the day of a flight — the "Log a flight" form shows your active minimums in a read-only, collapsible panel for reference only. A recency reminder appears on your logbook page (and can trigger an email notification) when a tagged threshold is exceeded, e.g. more days since your last flight than your own comfort-zone limit.

### Monitoring maintenance

- The dashboard shows a colour status badge (green / yellow / red) per aircraft.
- The Maintenance list view sorts items by urgency: overdue → due soon → scheduled, grouped by which engine/propeller/component each item is scoped to (or "Airframe / general" for items that aren't).
- When an item becomes overdue: a calendar item on the day after its due date
  (on the due day itself it is still "due soon"); an hours or landings item as
  soon as the counter reaches its due value. Tolerances some programmes allow
  (such as 10 % or 10 h on an inspection) are not applied: enter the extended
  value as the due figure if you use one. An item with no interval (done once,
  such as a one-time AD) is no longer due once it is marked serviced.
- Overdue items also appear as alerts on the dashboard.

Current engine and flight hours each start from the latest logged reading and
include the corresponding duration of later flights with no reading. When
replacing a meter, log the first reading from the new meter, then open **Edit
aircraft → Meter replacement**. Enter the aircraft’s lifetime hours at the
replacement minus the new meter’s starting reading. For example, if a zeroed
meter replaces one at 1,250 hours, enter an adjustment of 1,250 hours. Future
flights keep showing the raw readings in the logbook.

![Maintenance overview](screenshots/maintenance.png)

### Importing an Aircraft Maintenance Programme (AMP)

If you've built a structured maintenance task list for your aircraft — e.g.
by comparing it against a sister aircraft's programme and your shop's
tracking export — OpenHangar can import it as the aircraft's tracked
maintenance schedule, and later export it back out as a document matching
the official EASA Form AMP layout (AMC2 ML.A.302). **Import from
spreadsheet**, **AMP declaration**, and **Export AMP** are all on the
aircraft's Maintenance page. See
[the AMP import/export guide](maintenance_import.md) for the spreadsheet
template, the interval syntax, and the full import/export flow.

### Tracking airworthiness

Each aircraft has an **Airworthiness** page tracking Airworthiness Directives, Safety Information Bulletins, the ARC, and installed STCs.  Components are mapped to EASA Safety Publications Tool entries; a daily sync pulls newly published documents and marks them *pending review*, and each document then moves through a compliance workflow (complied / not applicable / deferred / question for your maintenance organisation).

![Airworthiness tracker](screenshots/airworthiness.png)

### Insurance and the Airworthiness Review Certificate (ARC)

An aircraft's insurance and ARC status are both driven by documents, not by a
manually-typed date: upload the current insurance certificate or ARC (via the
aircraft's Documents section, or the quick "Upload cert" button in its
Insurance/ARC panel) with a **Valid until** date, and OpenHangar tracks the
expiry from there. To renew, use **Replace** on the certificate in force in the
Documents list (or just upload the new one with the same document type).

A certificate uploaded as a PDF with text (as insurers send them, not a scan)
fills itself in: leave the type and the dates empty, and OpenHangar reads them
from the document ("Insurance certificate", "Period From … To …", "du … au …",
an ARC's expiry date). The message after the upload says what it read; edit
the document if that's wrong. A PDF it can't read is uploaded as it is.

The same rules apply to an aircraft's insurance and ARC and to a pilot's
medical certificate and licence (see [Pilot documents](#pilot-documents)):

- **In force** is the certificate that has started (its **Valid from** date has
  arrived, or it has none) and is valid the longest. Uploading an older
  certificate for your records never displaces the current one.
- The others are kept on file, marked **superseded** — still viewable and
  downloadable, for archival.
- A renewal uploaded ahead of time, with a **Valid from** date still in the
  future, is shown as **upcoming**: the current certificate stays in force
  until that date, then the renewal takes over and the old one is marked
  superseded (checked daily, so it happens on its own).
- As long as a renewal on file starts no later than the day after the current
  one ends, there is no "expires soon" warning or reminder — coverage is
  counted through the renewal. A real gap between the two is still reported.

A lapsed insurance certificate or ARC marks the aircraft **grounded**, exactly
like an open grounding snag — reservations warn or block the same way, and
both send an "expiring soon" reminder email (default 30 days ahead for
insurance, 60 days for the ARC; configurable per user under **Configuration →
Notifications**).

### Pilot documents

Your **Pilot profile** keeps your licence, medical certificate and other
personal documents (always marked sensitive). A medical certificate or licence
follows the same lifecycle as an aircraft's insurance and ARC (see above):
**Replace** on the one in force uploads its successor, the old one stays on
file as superseded, and a renewal can be uploaded ahead of time with a future
**Valid from** date.

Once a medical certificate is uploaded, it drives the **Medical expiry** on
your profile (the field becomes read-only) and so the "medical expiring"
reminder: no reminder while the next certificate is already on file.

### Understanding operating costs

Admins and owners can open **Likely missing airfield fees** from the aircraft’s **Expenses** page or from **Configuration → Data checks**. The review uses up to a year of earlier flights by the same aircraft at each airfield, with separate histories for takeoff and landing. It looks for at least three charges of the same kind and a consistent pattern among movements with a known fee status. Unreviewed movements have an unknown fee status. New flights get seven days for expenses to arrive.

Use **Record airfield fee** on a flight to enter a linked expense. The review also recognizes clearly labeled older expenses that are already linked to flights. For a suggestion, you can add an expense, link a matching existing expense on the same aircraft, confirm **No separate fee due** for an exemption or prepaid movement, or defer review for 30 days. Only the reviewer creates or links expenses.

The **Cost dashboard** (linked from the aircraft's Expenses section) splits expenses into fixed and operating categories and divides them by the hours actually flown, giving the true all-in hourly (wet) rate over a selectable period.

![Cost dashboard](screenshots/cost_dashboard.png)

Paid abroad in another currency? Record the expense in the amount actually charged to you (for example the euros on your bank statement), and open **Paid in another currency?** on the expense form to note what you paid at the counter (for example in GBP). That second amount is for your records only — it's shown next to the expense but never used in any calculation.

### Booking an aircraft

Booking forms and the calendar use the hangar's time zone. Instance
administrators can set it in **Configuration → Hangar time zone**, for
example to `Europe/Brussels`. The default is UTC. Changing the setting
changes how existing bookings are displayed while keeping their scheduled
times. During a clock change, choose an hour that occurs once.

When rental is enabled in your usage profile, each aircraft has a **booking calendar**.  Pilots request a slot; the owner confirms or declines, with automatic conflict detection and a cost estimate based on the aircraft's hourly rate.

![Reservations calendar](screenshots/reservations_calendar.png)

Creating or confirming a reservation on a **grounded** aircraft (an open grounding snag, expired insurance, or an expired ARC) shows a warning; a per-tenant setting can escalate this to a hard block for renters — owners are always allowed to proceed, since they may be booking the aircraft for the shop visit itself. Owners can also block out a period for planned maintenance downtime (e.g. an annual inspection) directly from the calendar; it conflicts with confirmed reservations the same way another confirmed reservation would.

### Renting your aircraft

For a sole operator who rents or lends their aircraft to other pilots, OpenHangar closes the loop from booking through to settlement: **authorize → reserve → check out → fly → check in → charge → settle.**

1. **Authorize renters.** From **Configuration → Renters**, record who is qualified to fly which aircraft (or the whole fleet), when the authorization was granted and when it expires, and the checkout flight that verified it. This is an owner-entered fact, not an automatic read of the renter's private pilot profile.

   ![Renter authorizations list](screenshots/renters_list.png)

2. **Check out and check in.** When a renter's reservation comes up, the check-out step captures counter readings, fuel state, and confirmation that the walk-around and the open-snag list were reviewed. Check-in captures the return counters and compares them against any flights logged during the rental window, flagging a discrepancy if they don't match.

   ![Dispatch check-out form](screenshots/dispatch_checkout.png)

3. **Review and finalize the charge.** OpenHangar drafts a rental charge automatically at check-in from the counter delta and the aircraft's rate settings (wet/dry, engine or flight time, minimum hours per day). The owner reviews the draft — adjusting hours, rate, or fuel credit if needed — and finalizes it, which posts a single, permanent entry to the renter's account. A finalized charge cannot be edited; corrections go through a reversal instead.

4. **Track the balance.** Each renter has a running account: finalized charges minus payments received. Owners record payments manually from the renter's account page; renters see the same balance and statement from their own **My account** page. Either view can export a CSV statement for a given period.

   ![Renter account statement](screenshots/renter_account.png)

### Sharing ownership of an aircraft

When the **Shared ownership** operating model is in use, two or more people can co-own an aircraft, each holding a defined share and their own capital account.

1. **Define the owners.** From the aircraft's **Manage owners** page, list each co-owner with their share percentage and buy-in amount (their initial capital contribution). Shares across all owners must sum to exactly 100%. This is also where you set the co-owner hourly rate and the billing start date — expenses and flights dated before that start are never billed.

   ![Manage owners](screenshots/manage_owners.png)

2. **The two cost tiers.** OpenHangar keeps two kinds of cost apportionment separate, following the standard co-ownership model:
   - **Fixed costs** — insurance, hangar fees, the annual inspection — are split among all co-owners in proportion to their share, regardless of who flew.
   - **Operating costs** — fuel, wear, and the aircraft's usage in general — are billed as flight hours × the co-owner hourly rate, charged only to whoever was PIC on that flight. A co-owner who didn't fly that month owes nothing for it.
   - Changes apply from then on: a fixed cost is split once, among the owners of the day, so a share sold later doesn't re-bill earlier costs; and each flight keeps the hourly rate it was billed at when the rate changes.

3. **Follow the capital account.** Each co-owner's capital account is simply: buy-in + payments made − their share of fixed costs − their own flying. The **billing dashboard** (reachable from the aircraft page) shows every co-owner's hours flown, fixed and operating liability for the selected period, payments received, and current capital balance in one place, and flags any balance that's been negative for longer than your configured threshold (**Configuration → Usage profile**, shared-ownership tenants only).

   ![Co-owner billing dashboard](screenshots/owners_billing.png)

4. **Record payments.** When a co-owner transfers money to the group (to top up their account or settle a negative balance), record it from the billing dashboard. Payments are permanent once saved — a mistaken entry is corrected with a "Reverse" counter-entry, not an edit.

5. **Snapshot a valuation.** At any point (typically end of year), record a **valuation snapshot** — an immutable capital-balance record for every co-owner as of that date. Because the underlying ledger is itself append-only, a snapshot never changes even as new activity is posted afterwards, so historical statements stay reproducible.

6. **Statements.** Each co-owner can view their own account and download a CSV statement from **My share** on the aircraft page; owners/admins can do the same for any co-owner from the billing dashboard.

CSV downloads preserve amounts and negative balances as numbers. Names, descriptions
and aircraft registrations that resemble spreadsheet formulas are prefixed with an
apostrophe in the exported file so they are treated as text. That apostrophe may
be visible when reading the raw CSV; the records in OpenHangar are unchanged.

### Managing documents

Upload any PDF, image, or document from the Aircraft or Component detail page.
Mark a document **sensitive** at upload time to hide it from renter/viewer roles
while keeping it visible to owners and admins. An expense's receipt is listed
with the aircraft's documents too, but only owners and admins see it, as they
alone see the expenses.

Backups, SMTP settings, and usage profile are managed from the **Configuration** page (administrators only):

![Configuration page](screenshots/config.png)

### Choosing your notifications

Every user picks which email notifications they receive — maintenance, airworthiness, reservation, pilot-currency, and crew-confirmation alerts — from **Configuration → Notifications**.  Administrators can additionally set fleet-wide defaults.

Owners and maintenance people also receive the **Weekly airworthiness digest** (on by default, switch it off there): every Monday, one email listing what is still open on the airworthiness side across the hangar's aircraft — items pending review or deferred, ARCs expired or expiring within the ARC warning period, and open questions with no update for 30 days. No email is sent in a week with nothing to report.

Owners and admins also receive the **Weekly data checks digest** (on by default, switch it off there): on Mondays, when the daily data checks (Configuration → Data checks) found differences between logged flights and their GPS tracks or counters that weren't open at the previous digest, one email says how many, per aircraft and kind. A difference left open isn't sent again the next week.

![Email notification preferences](screenshots/config_notifications.png)

---

## Roles & access control

Roles are per-person settings within an installation — they control what each user can see and do, regardless of which operating model is in use.  A sole operator with a single admin account has the same role system available as a flight school with dozens of members.

OpenHangar uses a role-based model combined with per-aircraft access grants.

| Role | Summary |
|---|---|
| **Admin** | Full access to everything including system configuration |
| **Owner** | Full access to fleet, maintenance, flights, and user management |
| **Pilot** | Log flights, create reservations; access limited to assigned aircraft |
| **Maintenance** | View and update maintenance; access limited to assigned aircraft |
| **Viewer (read-only)** | Read-only access to aircraft, maintenance and flights (limited to assigned aircraft), plus personal features (passports, Places) |

Two additional roles — **Student** and **Instructor** — exist in preparation for the flight-school features.

A **Personal account** has no role at all: only the personal features (its own passports, Places, Where next?, profile and data export), with no access to the aircraft, reservations, maintenance or other pilots' logbooks. Friends who join through a passport invitation get one. For a non-pilot, choose:

- **Personal account** (invite them to a passport) when they only need passports and Places;
- **Viewer (read-only)** when they should also see the aircraft, maintenance and flights.

A Personal account can also keep its own pilot logbook (**Start my pilot logbook**, see the airfield passports section); its places and collections stay as they are.

When inviting a user, the owner selects their role and checks which aircraft they are allowed to access.  Admin and Owner roles automatically see every aircraft.

Beyond the base role, each user carries three capability flags, set per hangar (a person who also belongs to another hangar keeps that hangar's own settings there): **pilot** (personal logbook, reservations, flight logging), **maintenance** (edit aircraft and components, manage maintenance), and **view-only** (removes all write access regardless of the other settings).  Administrators can also fine-tune a per-aircraft permission grid (view/edit aircraft, maintenance read level, flight logging, reservations, …) or grant a user access to **all aircraft, including ones added later**.  See the [access control reference](access-control.md) for the full model and the default permissions per role.

The aircraft detail page adapts to each role: the sections shown, the actions available, and the order in which sections appear all change depending on who is viewing.  See the [aircraft detail layout reference](detail_layout_aircraft.md) for the full section-by-role matrix.

---

## Logbook reference

- [Aircraft logbook guide](logbook_airplane.md) — field definitions, EASA vs FAA columns, counter types.
- [Pilot logbook guide](logbook_pilot.md) — personal logbook fields, EASA FCL.050 mapping, currency rules.

---

## Glossary

| Term | Definition |
|---|---|
| **Hobbs** | Flight hour meter used to track aircraft usage |
| **Lifed part** | A component with a finite operational life measured in hours, cycles, or calendar time |
| **AD** | Airworthiness Directive — mandatory regulatory action issued by an aviation authority |
| **SB** | Service Bulletin — manufacturer advisory (may or may not be mandatory) |
| **CAMO** | Continuing Airworthiness Management Organisation |
| **POH** | Pilot's Operating Handbook — the aircraft-specific manual with limitations, procedures, and performance data |
| **EASA** | European Union Aviation Safety Agency |
| **FAA** | Federal Aviation Administration (United States) |
| **TOTP** | Time-based One-Time Password — used for two-factor authentication (2FA) |

---

## Contributing translations

OpenHangar is available in English, French, Dutch, Swedish, German and Spanish. If you'd like to help
translate it into another language, or improve an existing translation, visit
[hosted.weblate.org](https://hosted.weblate.org/engage/openhangar/) — no technical knowledge or
Git access required, just a free Weblate account.

### Offline data on a shared browser

Saved pages and offline logbook copies belong to one account and login, on any
device or browser. While that login is valid (30 days after signing in by default), a
page you opened before shows at once from its saved copy, and the server is asked in
the background: its answer refreshes the copy for next time, or removes it if your
access was withdrawn. Saving something marks the saved pages out of date, so you never
see a page older than your own last change: the main pages are refreshed in the
background straight away, any other page comes from the server once.

Signing out, switching accounts or the login ending deletes them; another account
signing in on the same browser cannot see them. As with any online account, sign out
on a computer other people use: until then, whoever opens OpenHangar there sees your
pages. A login ended on the server (a password change elsewhere, access removed by an
admin) is noticed at the next server answer: the page already shown stays until then,
and the tab then locks. Administrators can turn instant screens off for the whole
instance with `OPENHANGAR_INSTANT_PAGES=false` (see the configuration reference) if
screens seem to stay out of date: pages then come from the server first, and saved
copies are only used without a connection. Offline storage remains local device data,
not an encrypted vault against somebody with access to the browser profile or
developer tools.
