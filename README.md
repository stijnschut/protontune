# ProtonTune

**Automatically find the best launch options for all your steam games with ProtonDB-powered recommendations.**

ProtonTune is an interactive, menu-driven CLI tool that analyzes your installed
Steam library and hardware, cross-references ProtonDB community data, and helps
you configure the best Proton version and launch options per game — **safely**,
with automatic backups and explicit user confirmation before every change.

---

## Features

- **Hardware detection** — automatically identifies your GPU vendor and model
  to tailor recommendations (NVIDIA, AMD, Intel).
- **Steam library scanning** — detects installed games, including those in secondary libraries, from all Steam
  installation methods (native, Flatpak, Snap) without needing Steam to run.
- **Proton version inventory** — scans for official Valve Proton builds and
  custom builds (GE-Proton, Proton-GE, etc.).
- **ProtonDB integration** — uses the official [ProtonDB data dump]
  (https://github.com/bdefore/protondb-data) (ODbL-licensed) to score and
  recommend launch options per game. Downloaded and extracted automatically
  from GitHub when you choose to download it — no API keys or live endpoints needed.
- **Frequency-based scoring** — only launch options used by ≥15% of
  community reports are recommended. Noisy or hardware-specific options
  (GPU model names, driver paths, audio server choices, etc.) are
  automatically filtered out. `gamemoderun` is added only when it is installed.
- **Per-game workflow** — scan your library once, then pick individual
  games to view recommendations or apply optimisations.
- **Automatic backups** — every modification creates a timestamped backup of
  your Steam configuration files, with configurable retention.
- **Restore** — roll back to any previous backup from the interactive menu.
- **Per-game exceptions** — exclude specific games or force custom launch
  options via a version-control-friendly YAML file.
- **Settings** — configurable thresholds for confidence, report minimums,
  and backup retention.

## Installation

### Prerequisites

- **Python 3.10+**
- **pip** or **pipx**

### Install from GitHub

```bash
pip install git+https://github.com/hsh/Protontune.git
```

### Install via pipx (recommended for isolated installation)

```bash
pipx install git+https://github.com/hsh/Protontune.git
```

### Install from source

```bash
git clone https://github.com/hsh/Protontune.git
cd Protontune
pip install .
```

## Usage

Run ProtonTune from your terminal:

```bash
protontune
```

This launches the interactive menu:

```
╔════════════════════════╗
║ ProtonTune v0.1.0      ║
║ Steam Proton Optimizer ║
╚════════════════════════╝

 1  Scan library & hardware
 2  View recommendations (dry-run, no changes)
 3  Apply optimizations (creates a backup automatically)
 4  Restore a previous backup
 5  Refresh local ProtonDB data
 6  Manage per-game exceptions
 7  Settings
 0  Exit
```

### Typical workflow

```
1. Scan library & hardware    ← detects GPU, Steam games, Proton builds
2. View recommendations       ← select games and see proposed changes
3. Apply optimizations        ← select games, review the diff, and confirm
4. Start Steam and play!
```

### First-time setup

1. **Scan your system** — select option **1** to detect your GPU, Steam
   library, and installed Proton versions.
2. **Download ProtonDB data** — select option **5**, then option **1** to
   automatically download the latest data dump from GitHub (~60 MB).
   Alternatively, download manually from
   [github.com/bdefore/protondb-data](https://github.com/bdefore/protondb-data/tree/master/reports)
   and extract to `~/.config/steam-proton-optimizer/data/`.
3. **Preview recommendations** — select option **2**, pick a game, and see
   what Proton version and launch options are suggested.
4. **Apply optimisations** — select option **3**, pick the same game, choose
   whether to merge or replace launch options, review the diff, and confirm
   twice. A backup is created automatically first.

> The first recommendation lookup in a flat ProtonDB dump creates a local
> per-game index at `~/.config/steam-proton-optimizer/data/.protondb-index.sqlite3`.
> Later sessions reuse this index. ProtonTune rebuilds it automatically when
> the selected dump changes.

> **⚠️ Steam must be fully closed before applying changes.**
> ProtonTune checks for running Steam processes and will refuse to write if
> Steam is detected. It checks again immediately before writing and refuses
> to write if it cannot determine whether Steam is running.

### Steam installations and accounts

ProtonTune supports native Steam, Flatpak Steam, and Snap Steam. It reads
`steamapps/libraryfolders.vdf` to find games and Proton builds in secondary
libraries, and treats symbolic links to the same Steam installation as one
installation. If several Steam accounts are found, the preview and apply
screens ask which account to use. Changes are written only to that account
and its Steam installation. If an installation is missing its configuration
files, ProtonTune shows the missing paths.

### Applying changes

The preview and apply screens use the same recommendation. Before writing,
ProtonTune shows a diff of the current and proposed launch options and Proton
mapping.

- **merge** (default) keeps existing launch options and adds recommended
  options. If an existing environment variable or game argument conflicts
  with a community recommendation, the existing value is kept. Per-game
  forced launch options take precedence over conflicting existing values,
  while other existing options remain.
- **replace** must be chosen explicitly. It replaces the existing launch
  options with the recommended ones.

Native Linux games are left unchanged unless you force a Proton version for
them. ProtonTune detects native games from Steam's local application metadata
or the installed game files.

### Restoring backups

Backups record the original path of every file. Restoring first saves the
current state as another backup, then restores all files to those paths.
Backups created by earlier versions do not contain original paths. ProtonTune
restores these backups automatically when their destination is unambiguous,
such as a single native Steam installation and account. If the destination is
ambiguous, the restore menu asks you to choose a destination for each file.

## How It Works

### Data Flow

```
ProtonDB Data Dump (local)
         │
         ▼
┌────────────────┐     ┌──────────────────┐
│  Steam Library  │────▶│  Scanning        │
│  Scan           │     │  & Hardware      │
└────────────────┘     │  Detection       │
                        └────────┬─────────┘
┌────────────────┐              │
│  Proton        │              │
│  Installation  │──────────────┘
└────────────────┘              ▼
                        ┌────────────────┐
                        │  Game Selector  │────▶ Pick one or more games
                        └────────┬─────────┘
                                 │
                                 ▼
                        ┌────────────────┐
                        │  Scoring        │
                        │  Engine         │
                        │  (frequency     │
                        │   ≥ 15%)        │
                        └────────┬─────────┘
                                 │
                                 ▼
                        ┌────────────────┐
                        │  Preview / Diff │────▶ Show proposed changes
                        └────────┬─────────┘
                                 │
                                 ▼
                        ┌────────────────┐
                        │  Backup &      │
                        │  Apply         │
                        └────────────────┘
```

### Scoring Model

Launch options are scored by the **weighted frequency** of
Gold/Platinum community reports that use a specific option:

```
score(option) = weighted count(option) / total weight of reports
```

Reports lose weight with age, halving every year relative to the newest
report for that game. If no reports have dates, all reports count equally.

- An option must have a weighted frequency of at least **15%**, appear in at
  least two successful reports, and appear in at least 7.5% of those reports
  without weighting. Each environment variable receives only its
  highest-scoring value.
- Automatic recommendations are limited to compatibility settings, such as
  renderer choices and Proton synchronization fixes. Personal preferences
  (including skipping intros or launchers), mod-specific settings, and
  Steam Deck-specific settings are excluded. If most reports show that a game
  works without launch options, ProtonTune still recommends a Proton version
  and leaves the launch options unchanged.
- Wayland and X11 settings are recommended only when they match the detected
  display session. HDR settings come only from HDR detection.
- Automatic recommendations include installed compatibility wrappers such as
  `steam-run`. Personal wrappers for recording, overlays, display settings, or
  tuning (for example `obs-gamecapture`, `mangohud`, and `gamescope`) are not
  added automatically. Existing options are preserved when merging, and you
  can still add any option through `always_add` or forced launch options.
- Vendor-specific options are recommended only for the matching GPU vendor.
- Proton selection compares specific versions with the reported variants,
  including the default official Proton, Experimental, and GE. When the
  default official Proton has the most support, ProtonTune uses the newest
  installed official Proton. On CachyOS, an installed
  CachyOS Proton is preferred unless you force another version.
- Hardware-specific noise (GPU model names, driver paths, audio servers,
  keyboard layouts, etc.) is automatically filtered out.
- Cosmetic overlays (`MANGOHUD=1`) are excluded — they don't affect
  game compatibility.
- `gamemoderun` is added before `%command%` only when `gamemoderun` is
  installed.
- When an HDR display is detected, recommendations include
  `PROTON_ENABLE_HDR=1` and `DXVK_HDR=1`.
- Mutually exclusive options (e.g. `DXVK_ASYNC` vs `PROTON_USE_WINED3D`)
  are resolved — only the highest-scored option in each conflict group is kept.

This approach ensures recommendations are **conservative and generalisable**:
only options that a meaningful number of users actually needed.

### Safety

- **Steam must be closed** — the tool refuses to write if Steam is running.
- **Backups first** — every modification is preceded by a full backup of
  `config.vdf` and `localconfig.vdf`.
- **Confirmation required** — a diff preview is always shown and must be
  explicitly confirmed before any changes are written.
- **No auto-install** — missing Proton versions are reported with a fallback,
  never downloaded automatically.

## Configuration

### Per-Game Exceptions

Edit `~/.config/steam-proton-optimizer/exceptions.yaml` manually or use menu
option 6:

```yaml
exclude:
  - "123456"          # Never modify this game
force_options:
  "789012": "DXVK_ASYNC=1 %command%"
force_proton:
  "345678": "GE-Proton9-25"
```

Forcing only a Proton version leaves the game's launch options unchanged.
Forcing only launch options also applies the recommended Proton version when
one is available; otherwise the current Proton setting is kept. If both are
forced, both are applied. Proton names can be display names such as
`Proton 9.0` or Steam identifiers such as `proton_9`.

`always_add` sets personal launch options that are added to every
automatically recommended game:

```yaml
always_add: "mangohud"
```

If either YAML file is malformed, ProtonTune reports an error and leaves the
file unchanged until you fix it.

### ProtonDB data

Use menu option **5** to download the latest ProtonDB dump from GitHub, list
available dumps, delete downloaded files, or view manual download instructions.
ProtonTune selects the newest extracted dump by date. The current archive
contains `reports_piiremoved.json`; older per-game `reports/` directories and
legacy CSV and JSON files are also supported. A flat dump is loaded once per
run and reused until the file changes.

### Settings

Accessible via menu option 7 or at `~/.config/steam-proton-optimizer/settings.yaml`:

| Setting | Default | Description |
|---|---|---|
| `max_backups` | 20 | Number of backups to retain |
| `min_reports_for_recommendation` | 3 | Minimum ProtonDB reports needed |
| `confidence_threshold` | 0.3 | Minimum confidence (0.0–1.0) to apply |

## Project Status

ProtonTune is in **alpha**. The core scanning, scoring, and configuration
injection are functional. Breaking changes may occur as the project matures.

### Roadmap

- [x] Hardware detection
- [x] Steam library scanning
- [x] Proton version inventory
- [x] ProtonDB data import (GitHub dump — flat JSON array)
- [x] Frequency-based scoring engine with noise filtering
- [x] Per-game interactive workflow
- [x] Backup and restore
- [x] Per-game exceptions
- [ ] Integration tests with real ProtonDB dumps
- [ ] More advanced conflict resolution
- [ ] Support for per-game environment variables

### Out of Scope

- Steam Deck-specific handling
- Live ProtonDB API calls or scraping undocumented endpoints
- Automatic download/installation of missing Proton builds
- Background or scheduled execution

## License

MIT — see [LICENSE](LICENSE).

The ProtonDB data dump is provided under the [Open Database License (ODbL)]
(https://opendatacommons.org/licenses/odbl/). It is not bundled with
ProtonTune. Download it through the application or place it manually in
`~/.config/steam-proton-optimizer/data/`.
