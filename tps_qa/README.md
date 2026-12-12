# TPS QA comparison app

A small Django web app that compares treatment planning system dose calculations before and after an upgrade
(the recalculate-and-compare step of AAPM MPPG 5.b routine QA). It reads the files written by the Eclipse script
`Constraint_Export_Prostate_HN.cs` (v2.0), pairs each old calculation with its new one, compares them, and gives
an overview, a detail page per pair, a printable QA report with a sign-off block, and a summary CSV.

It runs on one computer, needs no internet, and keeps everything in one folder (the program, a small SQLite
database). The grid files stay where the script wrote them; the app only reads them.

## What it does

1. **Import** a folder, chosen in the normal Windows folder window: reads every `.json` file the script wrote and the `.csv` files they name. File names are never parsed. Anything unreadable, or a JSON whose CSV is missing, is listed.
2. **Pair** old with new calculations, three ways:
   - within one export run: plans of the same course that are the same test, meaning the same image and the same treatment fields (the older calculation is the reference). The script's `calcOrder` / `counterpart` are not used, because they name the two most recently saved plans of a course, which are often two different tests. For this to work the script must export every plan of the course: set `PlansPerCourse = 999` in its settings block;
   - across export runs: the same course and plan Id exported at two different times (export a baseline before the upgrade, export again after it);
   - by hand, on the *Pair by hand* page (for a renamed copy, for example).
   Any pair can be hidden.
3. **Compare inputs** first: MU per field and total, calculation options, normalization, imaging device, assigned CT numbers, image and structure set, Rx and fractions; and, separately, the things expected to change after an upgrade (model names, Eclipse version, algorithm builds and calculation times read from the calculation logs).
4. **Compare dose grids** point by point, after checking both are on the same image, frame of reference, structure set, grid spacing and body structure (otherwise the pair is “not comparable” and the reason is shown). Each difference is shown in **percent and in cGy**. For phantom plans each field is also compared.
5. **Compare CT grids** (must be identical) and **constraint sets** (value changes, MET ⇄ NOT MET flips, structure volume changes).

### The rules used for dose

- Difference = new − old, in cGy and in percent. Percent is of the **local (old) dose** at each point by default; percent of the old maximum is a setting.
- A pair **passes** only if **every** point is within the tolerance (default 1 %). A percentage-of-points rule is a setting. Every point outside tolerance is listed with its coordinates, both doses, the difference in cGy and %, and an estimate of the positional shift that would explain it (approximate on a 4 mm grid, so those points are marked “needs review”).
- A missing point or empty cell means the dose was below that file's threshold. A point present in only one file agrees if its dose is no more than the other file's threshold plus the tolerance. Points missing from both files are ignored.
- Differences of 0.01 cGy or less are the rounding of the export (doses are written to two decimals) and count as agreement.
- Status: **Fail** (dose outside tolerance, CT numbers differ, or a constraint flips), **Review** (dose passes but a plan input differs, field doses could not be checked, constraint values changed, or the logs suggest the new plan was not really recalculated), **Pass**, or **Not comparable**.

All tolerances and dose-level bands are on the **Settings** page. Each result stores the settings it was computed with; use *Compare all again* after changing them.

## Traceability and hand checks

- **Hand-check sheet** (button on each pair's page, printable): for six points per pair (the highest dose, the largest difference, the middle of the high, medium and low dose levels, and one more spread over the dose range; always chosen the same way) it shows the coordinates, the line number and the exact text of that line in the old and the new CSV file, the exported doses, and the arithmetic written out with the numbers filled in. Read the dose at the same point in Eclipse, type it in, and the app stores the reading, who entered it and when, and how far it is from the exported value. That proves the script exported what Eclipse shows and that the app calculated correctly.
- **Second calculation:** the hand-check points are re-calculated by a separate piece of code that reads the raw text lines (not the main calculation). If the two ever disagree the pair fails.
- **File fingerprints:** the SHA-256 of every JSON and CSV file is recorded at import and checked again at every comparison. If a file changed on disk in between, the pair is marked for review. `certutil -hashfile "file" SHA256` in Command Prompt gives the same value.
- **Download every point (CSV):** all compared points of a pair with old dose, new dose, difference in cGy and percent, to re-calculate in Excel.
- **Audit trail** page: every import, comparison, settings change, pairing, Eclipse reading, download and sign-off, with the time and the Windows user.
- The QA report lists the app and script versions and, per pair, the files with their fingerprints, the result of the second calculation and how many Eclipse readings were recorded.

## Setting it up on a Windows workstation

You need Python 3.11 or newer (3.13 was used for testing). If the workstation has no internet, do steps 2–3 on a computer that has, then copy the folder across.

1. Copy the `tps_qa` folder to the workstation, for example `C:\Apps\tps_qa_app\tps_qa`.
2. Double-click **Start TPS QA.bat** in that folder. The first time, it sets up the Python packages (a few minutes) and creates the database; after that it starts in seconds. A browser tab opens at <http://127.0.0.1:8000>. Leave the black window open while you use the app; close it to stop the app.
3. Go to **Import** and press **Choose folder and import**. The normal Windows folder window opens; pick the export folder (for example `Y:\Physics\TPS_Reports`) and press *Select Folder*. The app imports it and runs the comparisons. Next time the window opens at that folder, and *Import again* in the list of earlier imports re-reads a folder in one click.

There is nothing to type. Without internet on the workstation: on an internet computer with the same Python version run
`py -m pip download -r requirements.txt -d wheels`, copy the `wheels` folder into the `tps_qa` folder, and then double-click
**Start TPS QA.bat**; it installs from that folder.

The app only listens on this computer (127.0.0.1), so nobody else on the network can open it. It has no log-in.

## Running it on a server (hospital network, port 2010)

Double-click **Start TPS QA server.bat** on the server instead of *Start TPS QA.bat*. It serves the app to the
network on port 2010 with the Waitress web server (not Django's development server). Other computers open
`http://<server name>:2010/`. To use another port, change the number near the top of that bat file.

- The server's firewall must allow incoming connections on TCP port 2010. Ask IT to open it.
- On the Import page you type the export folder as the **server** sees it (a network path such as
  `\\fileserver\Physics\TPS_Reports`), because the folder window cannot be shown on your screen from a server.
  The account that runs the app on the server needs read access to that folder.
- The app has no log-in, and the database holds patient names and IDs. Everyone who can reach the server on
  port 2010 can see them. Keep it on the clinical network only.
- The app stops when the window is closed or the server restarts. To keep it running without anyone logged in,
  ask IT to run `Start TPS QA server.bat` as a scheduled task "at startup" or as a Windows service.
- Run only one copy at a time against the same database.
- On Linux: `python -m venv .venv; .venv/bin/pip install -r requirements.txt; .venv/bin/python manage.py migrate; .venv/bin/python serve.py`.

If you prefer, importing from the command line does the same as the Import page:
```
.venv\Scripts\python manage.py import_exports "Y:\Physics\TPS_Reports"
.venv\Scripts\python manage.py compare_all
```

## Trying it without patient data

```
.venv\Scripts\python manage.py make_synthetic C:\TPS_QA\synthetic
```
then import `C:\TPS_QA\synthetic` on the Import page. This writes made-up exports in the script's exact format (a synthetic phantom, no patient data): one pair that
is identical, one with a 3 % hot spot, a prostate plan whose constraint result flips, one on a different image,
and one pair made by the script's own within-run pairing with a small MU change.

Run the automated tests with `.venv\Scripts\python manage.py test qa`.

## Patient data

The database holds patient name and ID from the JSON files, and the app reads the grid files where they are.
Keep the app and its database on the clinical network. Never copy real exports or the database into this
program's folder if the folder is shared or put under version control; the `.gitignore` excludes the database.

## What it does not do

It covers the recalculate-and-compare part of MPPG 5.b only: not file checksums, not the choice of reference
plans. A 4 mm grid can show a 1 % dose change but cannot resolve a 1 mm shift.

## Known issue in the export script (v2.0)

For electron (EMC) plans the field-dose columns come out about 7.8 times too high, so the field doses do not
add up to the plan dose (the script's own `fieldSumCheck` shows about 680 % of max). The plan dose column is
unaffected. The app detects this from `fieldSumCheck` and skips the per-field comparison for those plans.
