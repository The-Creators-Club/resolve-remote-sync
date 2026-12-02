# Refreshing Timeline Cards on the NAS

The operator runbook for getting new Timeline Cards code onto the dashboard's
`/cards` mount. Written 2026-09-03, when the 2026-09-03 cards wave
(KNOWN_BUGS CR-122..CR-137) needed shipping and there was no doc that said
how.

**This is not a dashboard release and not a companion release.** Three
different things are shipped three different ways, and reaching for the wrong
one is the usual mistake:

| what | how | where it is written down |
|---|---|---|
| the dashboard (`ccsync_dashboard`) | image-mode OTA: `build_dashboard_bundle.py` -> `publish_feed.py --kind dashboard` -> Settings -> Packages -> [ APPLY ] | `docs/RELEASE.md` §6, "Deploy the dashboard" |
| **Timeline Cards** | **re-ship the checkout into `<host-root>/cards-web` and RESTART the container** | this document |
| companions | `tools\ship.cmd` / the upgrade channel | `docs/RELEASE.md`, `docs/RELEASE_PATHWAYS.md` |

`docs/RELEASE_PATHWAYS.md` ("Neither pathway is 'the dashboard's own code'")
says the same in one sentence: *Timeline Cards ships separately again
(`install_dashboard_app.py` re-ships `[timeline_cards] src` -> `cards-web`
even in image mode)*.

> **Just want to ship it?** The recipe, as actually run (last: 2026-10-29,
> Cards `7230be2` on image `sha256:1b0ca386…`), is
> [The usual deploy](#the-usual-deploy-the-recipe) below: commit in
> `E:\Projects\Editing`, read the LIVE image digest off the NAS, then one
> PowerShell line on creator-1 --
> `. .\tools\load_secrets.ps1; dashboard\.venv\Scripts\python.exe server\install_dashboard_app.py --mode image --container-image ghcr.io/the-creators-club/ccsync@sha256:<live> --cards-commit <sha> --music-data none --yes`
> -- `--dry-run` first. A "health check FAILED" at the end is usually
> premature; check `docker ps` before rolling anything back.


## Why it works this way

`dashboard/src/ccsync_dashboard/cards.py`'s module docstring is the contract,
and the part that matters here is that **the code is another repo's
checkout**. The mount does not import a package from the image or from an OTA
bundle; `checkout_src()` reads `DASH_CARDS_SRC`, `_add_to_path()` appends it
to `sys.path` (appended, never prepended), and `import_cards()` then does:

```python
handler = importlib.import_module("multicam_pipeline.cards.handler")
project_agent = importlib.import_module("multicam_pipeline.cards.project_agent")
```

`docs/CONFIG.md` on `DASH_CARDS_SRC`: *the MulticamPipeline checkout
`multicam_pipeline.cards` is imported from -- `/cards-app` in the container,
shipped there by `install_dashboard_app.py` from `[timeline_cards] src`. **Not
on `PYTHONPATH`**: another repo's tree is never in the image or in a code
bundle, so `cards.py` appends this to `sys.path` itself.*

`docs/DOCKER.md` ("The Timeline Cards mounts") has the mount table:

| what | where it comes from | mount |
|---|---|---|
| the code (another repo's checkout) | `CARDS_SRC` / `[timeline_cards] src` -> `<host-root>/cards-web` | `/cards-app:ro` |
| the vault | `[timeline_cards] vault_host` | `/vault:rw` |
| the footage share | `[timeline_cards] media_host` | `/media:ro` |

and the line that makes this doc necessary: **`/cards-app` is a mount in IMAGE
MODE TOO -- the only code mount that is.** The vendor image carries `/app`,
`/broll-app`, `/music-app` and `/ytdl-app` as layers; it cannot carry a tree
from a different repository. So on this studio's image-mode stack, a dashboard
OTA update ships everything EXCEPT Timeline Cards.

On the TrueNAS host today (`site.toml`: `[apps] root =
"/mnt/tank/apps/ccsync-dashboard"`), that tree is:

```
/mnt/tank/apps/ccsync-dashboard/cards-web        ->  /cards-app:ro
```

It is root-owned and world-readable, mounted read-only, and it is **not a git
checkout** -- nothing on the NAS pulls, and there is no remote to pull from.

Since 2026-09-11 it is **an export of one commit** (`git archive`), not a copy
of anybody's working tree. `[timeline_cards] src` still names a checkout, but
that path is now a POINTER: the deploy asks git which repository it is in,
exports `<commit>:<subtree>` out of that repository into a fresh temp
directory, and ships THAT.

```toml
[timeline_cards]
enabled = true
src = 'E:\Projects\Editing\Resolve\MulticamPipeline'
```

**Why the snapshot.** An archive of a commit holds the tracked files of that
commit and nothing else: no untracked file, no uncommitted edit, no ignored
`scratch/`, no `.git`. The everyday checkout is normally mid-something, and
"what is live on /cards" used to be answerable only by diffing files. Now the
deploy writes a marker into the tree it ships:

```
/mnt/tank/apps/ccsync-dashboard/cards-web/DEPLOYED_COMMIT
```

```
commit=8cac87f0...            short=8cac87f0aa12
ref=main                      repo=E:\Projects\Editing
subtree=Resolve/MulticamPipeline
subject=<the commit's first line>
committed=...                 exported=...
```

Plain `key=value` lines, so a shell, PowerShell and a person all read it
without a parser. The same facts are recorded on the machine that ran the
deploy, at `~/.ccsync/state/cards_deployed.json`, because
`tools\check_deploy_drift.ps1` reports them and has no NAS shell.

**History (what this replaced).** Until 2026-09-11 the recipe used a second
checkout beside the everyday one, `E:\Projects\Editing-ship`: a detached git
worktree the operator moved to the commit being deployed and `git clean`ed by
hand, purely so that unfinished edits could not ship. It worked when the
discipline was followed, it silently shipped a working copy when it was not,
and it left nothing on the NAS saying which commit was live. The snapshot has
both properties by construction, so the worktree is retired and nothing in
this repo points at it any more.


## What gets copied

**The minimal set the mount needs is the `multicam_pipeline` package** --
`cards.py` imports exactly two modules out of it
(`multicam_pipeline.cards.handler` and `multicam_pipeline.cards.project_agent`)
and they pull the rest of the package in themselves, which is why `cards.py`
imports by NAME and holds no list of the twenty modules involved. The deploy's
own pre-flight tests for one file and nothing else
(`server/install_dashboard_app.py`):

```python
ship_cards = bool(cards_src and (cards_src / "multicam_pipeline" / "cards"
                                 / "handler.py").is_file())
```

**What is actually shipped is the whole snapshot minus an exclude list**, and
that is fine -- a read-only copy of a package tree, not an install:

```python
CARDS_EXCLUDE_DIRS = BROLL_EXCLUDE_DIRS | {
    "docs", "deploy", "scratch", "golden", "tools", ".claude",
}
```

(plus `.venv`, `__pycache__`, `.pytest_cache` from `EXCLUDE_DIRS`). Note what
is NOT excluded: **`tests/` goes to the NAS**. Nothing imports it there and it
costs a few MB; leave it, so that a served page can be diffed against the
golden files that describe it. Do not add `tests` to that list to "tidy up" --
`tests/golden/page.html` is the only thing on the NAS that says what the page
should look like. (verify: no code reads `/cards-app/tests` at runtime; this
is a read of the imports, not a measurement.)


## The usual deploy (the recipe)

This is how it is actually done, from **creator-1** (the base rig), in
`E:\Projects\Editing\ccsync`. Written down 2026-10-29 after a deploy that had
to fish for it; it is the recipe Claude on creator-1 had been carrying in its
memory (`cards-only-deploy-recipe`, owner-confirmed 2026-09-30) and it ran
cleanly that day. Do not run a BARE `install_dashboard_app.py` (see step 2).

**1. Commit the Cards change** in `E:\Projects\Editing` (subtree
`Resolve/MulticamPipeline`). The deploy ships a `git archive` of ONE COMMIT
from the local repo, so the commit is what matters; pushing to GitHub is
good hygiene but the deploy does not need it. Before deploying, look at what
else rides along -- everything between the live commit and yours ships:

```powershell
# the live commit is in DEPLOYED_COMMIT on the NAS (step 2 prints it)
git -C E:\Projects\Editing log --oneline <live sha>..<new sha> -- Resolve/MulticamPipeline
```

**2. Read the LIVE image digest off the NAS.** `site.toml [stack] image` is
STALE (it still pins the 0.7.69 digest from 2026-09-27 while the dashboard
runs a newer image under its OTA code), and a bare run recreates the
container on whatever `site.toml` says -- i.e. rolls the dashboard back. Put
this in a `.sh` file and run it with Git Bash **from a PowerShell that has
dot-sourced the secrets** -- never inline it through PowerShell or `bash -s`
quoting, and never put the password on a command line or on stdin ahead of a
script (2026-10-29: a `bash -s` attempt executed the password line as a
command and printed it in the error):

```bash
#!/bin/bash
# live.sh -- prints the live image and the live Cards commit
printf '%s\n' "$TRUENAS_PW" | ssh -o BatchMode=yes truenas \
  "sudo -S -p '' sh -c 'docker inspect ix-ccsync-dashboard-dashboard-1 --format {{.Config.Image}}; grep -E \"^(commit|subject)=\" /mnt/tank/apps/ccsync-dashboard/cards-web/DEPLOYED_COMMIT /mnt/tank/apps/ccsync-dashboard/sorter-web/DEPLOYED_COMMIT'"
```

```powershell
. .\tools\load_secrets.ps1; & 'C:\Program Files\Git\bin\bash.exe' live.sh
```

**3. Dry run, then the real run -- secrets and deploy in ONE PowerShell
command** (each new PowerShell -- and each Claude tool call -- is a fresh
session, so env vars from an earlier one are gone; `load_secrets.ps1` must be
DOT-sourced, the leading `.`):

```powershell
. .\tools\load_secrets.ps1; dashboard\.venv\Scripts\python.exe server\install_dashboard_app.py --mode image --container-image ghcr.io/the-creators-club/ccsync@sha256:<live digest> --cards-commit <sha> --sorter-commit <live sorter sha> --music-data none --yes --dry-run
. .\tools\load_secrets.ps1; dashboard\.venv\Scripts\python.exe server\install_dashboard_app.py --mode image --container-image ghcr.io/the-creators-club/ccsync@sha256:<live digest> --cards-commit <sha> --sorter-commit <live sorter sha> --music-data none --yes
```

**Always pin `--sorter-commit` to the live sorter commit** (the sorter-web
`commit=` line `live.sh` prints). One run re-ships the Footage Sorter too, and
its default is footage-sorter `master`, which is far behind what runs. On
2026-11-29 two Cards deploys without it rolled `/sorter` back from `ca9a8e0`
(folder share links, Download...) to a Nov 10 master, and every
`share.thecreatorsclub.co` link answered 404 until it was redeployed on
2026-12-02.

What each flag is for:

| flag | why |
|---|---|
| `--mode image` | this site is image mode. Since 2026-11-11 the flag implies `--recreate` ONLY when the image named beside it is not the one the running container already has; with the live digest it prints `NOT re-creating the app` and the run is a restart. Nothing under `<host-root>` is deleted either way |
| `--container-image <live digest>` | pins the image that is ALREADY live, so only Cards changes (step 2). **A digest that is not the live one still re-creates the app WITH that image**, which is how a stale digest rolls the dashboard back: read it off the NAS (step 2), never out of `site.toml` |
| `--cards-commit <sha>` | the commit to ship; default `main` (also `CARDS_COMMIT`) |
| `--music-data none` | the default `auto` pushes any of the ~1.4 GB of music data the NAS lacks -- not part of a Cards deploy |
| `--yes` | only matters for the recreate's confirmation |

**What changed on 2026-11-11 (audit deploy-nas-1), and what has not been proven yet.** Passing
`--mode image` used to delete the TrueNAS app and create it again on every run of this
recipe, whatever the image. It now asks the running container which image it has
(`mode_flag_needs_recreate` in `install_dashboard_app.py`) and only restarts it when that is
the image on the command line. A dry run connects to nothing, so `--dry-run` still prints
`implying --recreate`; the real run prints one of two lines near the top, and that line is
what to read: `NOT re-creating the app` (the routine case) or `implying --recreate` (the
digest is not the live one: stop and check it before answering the confirmation). **This
path has been tested against a fake NAS only. The first real run should be watched: it must
end in `restarted container`, not `deleted app for re-create`.**

A run with NEITHER `--mode` nor `--container-image` never re-creates on this site either
(`site.toml` says `mode = "image"`, and without the flag the script takes the restart path,
which keeps the container's current image whatever `[stack] image` says). That is the
shorter recipe, and needs no digest; it is not the documented one only because it has not
been run here yet.

Not used: `--no-ffmpeg` (the ffmpeg step is idempotent and skips when it is
provisioned), `--rollback-on-unhealthy` (image mode has no app tree to roll
back to).

**Secrets.** `tools\load_secrets.ps1` decrypts the DPAPI file
`%LOCALAPPDATA%\ccsync\secrets\operator.xml` (alex on creator-1 only) into
`TRUENAS_PW`, `SYNCTHING_API_KEY`, `DASH_REPORT_TOKEN`, `DASH_SESSION_SECRET`
and `BROLL_INGEST_TOKEN`, and derives `DASH_RELEASE_PUBKEYS` (image mode
refuses without it). `ANTHROPIC_API_KEY`, `TRUENAS_API_KEY` and
`DASH_CARDS_TOKEN` show as **unset** in the dry run -- that is normal: the
live container runs with all three empty (recorded 2026-09-08, "not a
regression"); AI keys live in the dashboard's Settings -> AI providers. The
deploy works from Claude's PowerShell on creator-1 and from a desktop-session
task; over a key-based SSH logon the DPAPI file may not decrypt.

**What the end of the run looks like** (2026-10-29), and what is NOT a
failure:

```
installed Timeline Cards: commit 7230be21e0d2 (7230be2), marker DEPLOYED_COMMIT in .../cards-web
pulled image: ghcr.io/the-creators-club/ccsync@sha256:1b0ca386...
deleted app for re-create: ccsync-dashboard
app create job ... accepted; waiting for it to finish ...
code root: a code bundle applied OVER THE AIR (/data/code/0.7.76/src) ...
FAILED: /api/v1/health did not answer from inside the container on port 8480.
```

The **FAILED** line (and exit code 1) came seconds before the container went
healthy -- on 2026-10-04 and again on 2026-10-29. Until 2026-11-11 exit 1
was also printed whenever the repo's dashboard VERSION was ahead of what was
live (the gate asked for the repo's version, which an image-mode deploy never
ships); the gate now reads the version that is serving BEFORE the restart and
expects that one back (audit deploy-nas-3), so that cause is gone. **Do not
roll back on a FAILED line alone**: check `sudo docker ps` (wanted:
`ix-ccsync-dashboard-dashboard-1 ... (healthy)`) and the Verify section first.

### Mechanics: what the deploy does with `--cards-commit`

To pin another commit (a rollback, or a branch under test), name it:

```powershell
dashboard\.venv\Scripts\python.exe server\install_dashboard_app.py --cards-commit 8cac87f
dashboard\.venv\Scripts\python.exe server\install_dashboard_app.py --cards-commit release/civil-defence
```

Any branch, tag or hash the repo holds; `CARDS_COMMIT` in the environment does
the same. The run prints the snapshot before it moves anything:

```
Timeline Cards snapshot: 8cac87f0aa12 (main) of E:\Projects\Editing -- the cards page
```

and **refuses, before anything is touched**, if the ref does not exist, if that
commit has no `Resolve/MulticamPipeline`, or if the export comes out empty.
Each refusal is a sentence naming the ref and the repo.

The escape hatch is `--cards-src-dir <path>` (or `CARDS_SRC` in the shell):
ship that DIRECTORY as it stands, warts and all. It is for a tree that is not a
git checkout, or for deliberately testing a working copy. The run says so in
its own line, and no `DEPLOYED_COMMIT` is written, because there is no commit
to name.

Do the `--dry-run` first and read what it says about `cards-web`. What this
does for Timeline Cards (step 2g in `install_dashboard_app.py`) is the same
staged-verify-swap every code tree gets:

1. upload the snapshot (minus the excludes) into a fresh `mktemp` staging dir;
2. verify the staged copy by **file count AND total bytes** against the local
   manifest -- a transfer that wrote every file but truncated the last one
   passes a count-only check;
3. build `cards-web.new` from it and verify that;
4. `mv cards-web cards-web.old.<timestamp>` then `mv cards-web.new cards-web`
   -- an atomic rename, and it rolls back if the second `mv` fails;
5. prune older backups, **always keeping the one just replaced**;
6. restart the container (step 3 of the deploy).

The SSH host key is pinned by the toolchain itself (`[nas] ssh_hostkey` in
`site.toml`, per CLAUDE.md: a changed key is a refusal, never a re-trust), so
there is nothing to do about host keys on this route. That is the main reason
to prefer it.

**On this image-mode stack the run also touches the dashboard container.** It
pushes no dashboard code in image mode (`push_code = not image_mode`) but it
does restart the app, which is exactly what step 3 below needs anyway. If the
repo's dashboard VERSION is ahead of what is live, deploy the dashboard first
(`docs/RELEASE.md` §6) -- that is the deploy order in KNOWN_BUGS' batch header:
dashboard, then this, then the companions.


## The by-hand route (emergency only)

Used on 2026-09-02 for a one-file fix (KNOWN_BUGS CR-101). It is a staged copy
plus an atomic rename, done by hand, and it exists for the case where the
whole deploy cannot be run. **Everything in this section is marked (verify):
it is reconstructed from what the supported route does, not from a scripted
path in this repo.**

```bash
# (verify) from the base rig, in Git Bash. The host key must already be
# trusted for OpenSSH; the pin the toolchain uses is [nas] ssh_hostkey in
# site.toml and it is an ed25519 key.
REPO='/e/Projects/Editing'
NAS=truenas_admin@192.168.0.102
ROOT=/mnt/tank/apps/ccsync-dashboard

# Take the same snapshot the deploy takes -- a commit, never the working
# copy (2026-09-11). SRC is then a throwaway export, not a checkout.
SRC=$(mktemp -d)/tree; mkdir -p "$SRC"
COMMIT=$(git -C "$REPO" rev-parse --verify 'main^{commit}')
git -C "$REPO" archive --format=tar "$COMMIT:Resolve/MulticamPipeline" | tar -x -C "$SRC"
test -f "$SRC/multicam_pipeline/cards/handler.py" || { echo "empty snapshot"; exit 1; }
printf 'commit=%s\nshort=%s\nref=main\nrepo=%s\nsubtree=Resolve/MulticamPipeline\n' \
  "$COMMIT" "${COMMIT:0:12}" "$REPO" > "$SRC/DEPLOYED_COMMIT"

rsync -a --delete \
  --exclude .git --exclude .venv --exclude __pycache__ --exclude .pytest_cache \
  --exclude docs --exclude deploy --exclude scratch --exclude golden \
  --exclude tools --exclude .claude \
  "$SRC/" "$NAS:/tmp/cards-web.new/"                      # (verify)

ssh "$NAS" "sudo sh -c '
  test -f /tmp/cards-web.new/multicam_pipeline/cards/handler.py &&
  rm -rf $ROOT/cards-web.prev &&
  mv $ROOT/cards-web $ROOT/cards-web.prev &&
  mv /tmp/cards-web.new $ROOT/cards-web &&
  chown -R root:root $ROOT/cards-web'"                     # (verify)
```

Three things about that, each of which has bitten someone:

* **The `test -f` is the point.** An empty or half-copied `cards-web` is a
  silently absent feature behind a green healthcheck: `/cards` reports
  `absent`, the nav link disappears, and nothing errors.
* **`--delete` into a staging dir, never into the live tree.** The live tree
  is only ever replaced by a rename. `rsync --delete` straight onto
  `cards-web` is the "no step may leave the live tree gutted" rule broken.
* **Keep the previous tree.** The supported route keeps it as
  `cards-web.old.<timestamp>`; by hand, `cards-web.prev` (above) is the same
  idea and the rollback in the last section assumes it.

A single PAGE file (`multicam_pipeline/cards/page/*.js`, `cards.css`,
`cards.html`) is the one thing that can be copied in place without a restart:
`render_page` re-reads it on mtime. That is what CR-101 did (previous file
kept as `.bak-20260902`). It does **not** generalise to a `.py`.


## Restart the container -- this is not optional

**Python modules load once.** `cards.py` imports
`multicam_pipeline.cards.handler` and `...project_agent` at mount time, and
the mounted app holds a live `ProjectAgentEngine` with background threads
(the library sweep, the ffmpeg worker, the translation and search runs). New
`.py` bytes on disk change nothing at all in a running dashboard.

There is a second reason, and it applies even to a pure page-file change made
through the supported route: **the swap changes the directory's inode, and the
container bind-mounts it**, so the running container keeps serving the OLD
inode until it is restarted (`install_tree`'s docstring; a redeploy alone was
observed not to do it, 2026-07-24). `docker restart` re-resolves bind mounts.

The supported route restarts as part of the deploy (`restart_dashboard_container`
-> a direct `docker restart` on TrueNAS, because `/app/redeploy` was observed
NOT to restart the container on TrueNAS 25.10). By hand:

```bash
ssh "$NAS" 'sudo docker restart ix-ccsync-dashboard-dashboard-1'
```

The container name is `ix-<app_name>-dashboard-1` -- the TrueNAS Apps compose
convention, `truenas.TruenasBackend.dashboard_container`, and `ccsync-dashboard`
is `APP_NAME`. `sudo docker ps` confirms it if a DSM/TrueNAS update ever
changes the convention.

Give it ~20 s. `/cards`' engine starts with the mount, and a restart also
re-runs the picker's memory read from `/data/cards/cards_ui.json`, so the page
comes back on the same episode root it was on.


## Verify

In this order. The first two are cheap and catch the two failure shapes that
look like nothing.

0. **The right commit is live.** `tools\check_deploy_drift.ps1` has a TIMELINE
   CARDS section that reads the deploy's own record and says whether `main`
   has moved past what was shipped:

   ```
   -- TIMELINE CARDS (/cards, another repo's commit)
     deployed commit            8cac87f0aa12  (main)
     OK    /cards was shipped from main at 8cac87f0aa12, which is still its head
   ```

   On the NAS the same fact is `cat
   /mnt/tank/apps/ccsync-dashboard/cards-web/DEPLOYED_COMMIT`. A machine that
   has not deployed since 2026-09-11 has no record and the doctor says NOT
   CHECKED, which is not a pass.
1. **The mount is up.** `GET /api/v1/health` reports
   `"/cards": {"status": "mounted"}`. `absent` means the tree is not there or
   is incomplete (an operator problem, and it logs at WARNING); `disabled`
   names which setting is off. Unauthenticated (e.g. `curl -k
   https://truenas.tail26290e.ts.net:9443/api/v1/health`) it only says
   `{"ok": true, "version": ...}`; without a session the quick proxy is
   `GET /cards/` -> 303 to `/login` (mounted) versus 404 (absent).
2. **The page is the NEW page.** `GET /cards/` with a session cookie and
   compare its size against the checkout's `tests/golden/page.html`, which the
   2026-09-03 wave regenerated from **691 497 -> 748 009 bytes**. The golden is
   generated from a standalone server on an empty root, so it is not
   byte-identical to what the mount serves; treat the number as "the page grew
   by ~56 KB, not 'the page is 691 KB again'". (verify: no check in this repo
   compares the served page to that golden.)
3. **Markers carry `kind`.** `GET /cards/api/state` and look at a `## §`
   heading's marker: it must have `"kind": "section"` (CR-122). This is the
   single best proof that the SERVER half of the wave is live -- a page
   refresh cannot fake it.
4. **The categories strip renders.** Open `/cards/`, go to the staged shelf:
   `#scats` (the chip strip) is a sibling of `#slist` and is drawn by
   `page/12-cats.js`; right click a staged card offers **add to category**
   (CR-131). This is the proof that the PAGE half is live and that the browser
   is not on a cached bundle -- hard reload if in doubt.
5. **A section recoloured Red is still a heading**, in the page and in the
   file (CR-122), and the overview drag of a section actually moves it
   (CR-127). These are the two the owner reported; do them by hand once.
6. **Nothing else on the dashboard moved.** The restart takes the whole
   dashboard with it, so glance at FLEET: the grid answers and lanes report.
   "The dashboard is what tells everyone whether their footage is syncing"
   outranks `/cards`.


## Rollback

The previous tree is still on the NAS -- that is what the rename buys.

```bash
# (verify) supported route: the backup is named in the deploy's own output,
# "installed code: <target> (previous code kept at <target>.old.<ts>)".
ssh "$NAS" "sudo sh -c '
  mv $ROOT/cards-web $ROOT/cards-web.bad &&
  mv $ROOT/cards-web.old.<timestamp> $ROOT/cards-web'"
ssh "$NAS" 'sudo docker restart ix-ccsync-dashboard-dashboard-1'
```

There is a second rollback since 2026-09-11, and it is the tidier one when the
container is healthy: **re-deploy the previous commit**. The old tree's
`DEPLOYED_COMMIT` (or the record at `~/.ccsync/state/cards_deployed.json`)
names it, and

```powershell
. .\tools\load_secrets.ps1; dashboard\.venv\Scripts\python.exe server\install_dashboard_app.py --mode image --container-image ghcr.io/the-creators-club/ccsync@sha256:<live digest> --cards-commit <old sha> --music-data none --yes
```

(the same recipe as [The usual deploy](#the-usual-deploy-the-recipe) -- the
live digest pin matters just as much on the way back) puts exactly those
bytes back, marker and all. Use the rename when the problem
is that the deploy itself failed.

By hand, the same with `cards-web.prev`. The prune step keeps the most recent
backup and never one a container is still reading, so the copy you want is
there until the NEXT successful deploy, and only then.

If the tree is beyond saving, **`/cards` failing is not the dashboard
failing**: the mount is tri-state and never fatal (`cards.py`, and
ARCHITECTURE.md §4's three rules). Renaming `cards-web` aside and restarting
gives an `absent` `/cards` and a working dashboard, which is a legitimate
place to stand while the checkout is sorted out.


## See also

* `docs/CARDS_EDITOR.md` -- the NEW editor beside this page at `/cards/edit`
  (a Node child process the dashboard supervises and proxies; Node provisioned
  into `<host-root>/node`; `[timeline_cards] editor = true`). Its Cards
  commit rides this same recipe, but turning it on is also a DASHBOARD
  release first (a new dependency, so a rebuilt image).
* `dashboard/src/ccsync_dashboard/cards.py` -- the mount, its docstring, and
  the tri-state.
* `docs/DOCKER.md`, "The Timeline Cards mounts" -- the three mounts, the vault
  chown, and why `/media` and `media_map` are useless apart.
* `docs/CONFIG.md` -- every `DASH_CARDS_*`.
* `docs/TIMELINE-CARDS-INTO-CCSYNC.md` -- why any of this is in the dashboard
  at all (phase 3), and §9.4 for the original go-live runbook.
* `docs/RELEASE.md` §6 -- the dashboard's own release, which this is not.
* `site.example.toml`, `[timeline_cards]` -- the order to configure it in, and
  the two settings that fail in ways that look like something else.
* `KNOWN_BUGS.md` CR-100/CR-101 and CR-121..CR-137 -- what has actually gone
  wrong with this mount so far.
