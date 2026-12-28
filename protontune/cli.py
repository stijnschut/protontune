"""Interactive menu-driven CLI for ProtonTune."""

from __future__ import annotations

import sys
import traceback
from pathlib import Path
from typing import Optional

from rich import box
from rich.console import Console
from rich.panel import Panel
from rich.prompt import Confirm, IntPrompt, Prompt
from rich.table import Table
from rich.text import Text

from protontune import __app_name__, __version__, protondb
from protontune import config as steam_config
from protontune.config import (
    apply_changes,
    create_backup,
    get_all_localconfig_paths,
    get_config_vdf_path,
    list_backups,
    read_launch_options,
    read_proton_version,
    restore_backup,
    root_for_localconfig,
)
from protontune.exceptions import (
    add_exclusion,
    get_always_add,
    is_excluded,
    load_exceptions,
    remove_exclusion,
    set_always_add,
    set_forced_options,
    set_forced_proton,
)
from protontune.hardware import SteamCheckError, detect_hardware, is_steam_running
from protontune.launch import merge_launch_options, normalize_launch, settings_diff
from protontune.models import GameRecommendation, GPUVendor, SteamGame
from protontune.proton import resolve_proton, scan_proton_versions
from protontune.protondb import (
    delete_dump_file,
    download_and_extract,
    find_dump_file,
    get_dump_age_days,
    get_dump_info,
    list_available_dumps,
    list_dump_files,
)
from protontune.recommendations import build_recommendation, make_context
from protontune.settings import ConfigFileError, load_settings, update_setting
from protontune.steam import find_steam_roots, scan_installed_games
from protontune.utils import ensure_config_dir

console = Console()
_err = Console(stderr=True)


# ─── Helpers ────────────────────────────────────────────────────────────────

def _print_header(title: str) -> None:
    """Print a section header."""
    console.print()
    console.print(Panel(f"[bold cyan]{title}[/]", box=box.ROUNDED))
    console.print()


def _print_error(msg: str) -> None:
    """Print an error message."""
    _err.print(Text("Error: ", style="bold red") + Text(msg))


def _print_success(msg: str) -> None:
    """Print a success message."""
    console.print(f"[bold green]✓[/] {msg}")


def _print_warning(msg: str) -> None:
    """Print a warning message."""
    console.print(f"[bold yellow]⚠[/] {msg}")


def _print_info(msg: str) -> None:
    """Print an info message."""
    console.print(f"[bold blue]ℹ[/] {msg}")


def _wait_for_enter() -> None:
    """Prompt the user to press Enter to continue."""
    console.print()
    Prompt.ask("[dim]Press Enter to continue[/]", default="")
    console.print()


def _check_steam_closed() -> bool:
    """Check if Steam is running and warn the user."""
    try:
        running = is_steam_running()
    except SteamCheckError as e:
        _print_error(f"{e} No changes will be written.")
        return False
    if running:
        _print_error(
            "Steam is currently running. All Steam configuration changes require "
            "Steam to be fully closed. Please exit Steam and try again."
        )
        return False
    return True


def _report_missing_configs() -> None:
    """Explain which Steam installations cannot be modified and why."""
    for root in find_steam_roots():
        missing = []
        if not (root / "config" / "config.vdf").is_file():
            missing.append(str(root / "config" / "config.vdf"))
        userdata = root / "userdata"
        accounts = list(userdata.glob("*/config/localconfig.vdf")) if userdata.is_dir() else []
        if not accounts:
            missing.append(str(userdata / "<account>" / "config" / "localconfig.vdf"))
        if missing:
            _print_warning(
                f"Steam installation at {root} cannot be changed. Missing: "
                + ", ".join(missing)
            )


def _select_account(required: bool = True) -> Optional[tuple[Path, Path, Path]]:
    """Choose a Steam account and return its root, localconfig, and config."""
    accounts: list[tuple[Path, Path, Path]] = []
    for local in get_all_localconfig_paths():
        root = root_for_localconfig(local)
        config = get_config_vdf_path(root)
        if config:
            accounts.append((root, local, config))

    _report_missing_configs()
    if not accounts:
        if required:
            _print_error("Could not locate Steam configuration files.")
        return None
    if len(accounts) == 1:
        return accounts[0]

    console.print("[bold]Select the Steam account to use:[/]")
    for i, (root, local, _) in enumerate(accounts, 1):
        account = local.parents[1].name
        name = _account_name(root, account)
        label = f"{name} ({account})" if name else account
        console.print(Text(f"  {i}. {label} — {local}"))
    choices = [str(i) for i in range(1, len(accounts) + 1)] + ["0"]
    choice = Prompt.ask(
        "[bold]Steam account (0 to cancel)[/]",
        choices=choices,
        default="0",
    )
    if choice == "0":
        return None
    return accounts[int(choice) - 1]


def _account_name(root: Path, account: str) -> str:
    import vdf

    try:
        data = vdf.loads((root / "config" / "loginusers.vdf").read_text(encoding="utf-8"))
        for steam_id, user in data.get("users", {}).items():
            if str(int(steam_id) & 0xFFFFFFFF) == account and isinstance(user, dict):
                return str(user.get("PersonaName") or user.get("AccountName") or "")
    except (OSError, UnicodeError, SyntaxError, ValueError, AttributeError):
        pass
    return ""


def _gpu_vendor_display(vendor: GPUVendor) -> str:
    """Return a display-friendly GPU vendor string."""
    return {
        GPUVendor.NVIDIA: "NVIDIA",
        GPUVendor.AMD: "AMD",
        GPUVendor.INTEL: "Intel",
        GPUVendor.UNKNOWN: "Unknown",
    }.get(vendor, "Unknown")


def _select_games(games: list[SteamGame]) -> list[SteamGame]:
    """Show an interactive game picker and return the user's selection.

    Lets the user select games by number (single, comma-separated, or range).
    Returns the list of selected SteamGame objects.
    """
    if not games:
        _print_warning("No games found. Run option 1 (Scan) first.")
        return []

    _print_header("Select Games")

    # Paginate if more than 30 games
    page_size = 30
    total_pages = max(1, (len(games) + page_size - 1) // page_size)
    current_page = 0
    selected: list[SteamGame] = []

    while True:
        start = current_page * page_size
        end = min(start + page_size, len(games))
        page_games = games[start:end]

        console.clear()
        _print_header(f"Select Games (page {current_page + 1}/{total_pages})")

        table = Table(box=box.SQUARE)
        table.add_column("#", style="bold cyan", width=4)
        table.add_column("AppID", style="dim", width=10)
        table.add_column("Name")

        for i, game in enumerate(page_games, start + 1):
            excluded = "[dim]  (excluded)[/]" if is_excluded(game.app_id) else ""
            table.add_row(str(i), game.app_id, f"{game.name}{excluded}")

        console.print(table)
        console.print()
        console.print("[dim]Select by number (e.g. 3), range (3-8), or comma-separated (1,4,7)[/]")
        console.print("[dim]Type [bold]n[/] for next page, [bold]p[/] for previous, [bold]a[/] for all, [bold]done[/] to finish[/]")
        console.print()

        choice = Prompt.ask("[bold]Your selection[/]", default="done").strip().lower()

        if choice == "done":
            break
        elif choice == "a":
            selected = [g for g in games if not is_excluded(g.app_id)]
            skipped = len(games) - len(selected)
            msg = f"Selected all {len(selected)} games"
            if skipped:
                msg += f" ({skipped} excluded skipped)"
            _print_success(msg)
            break
        elif choice == "n":
            if current_page < total_pages - 1:
                current_page += 1
            continue
        elif choice == "p":
            if current_page > 0:
                current_page -= 1
            continue
        else:
            # Parse selection: single, range, or comma-separated
            indices: list[int] = []
            for part in choice.split(","):
                part = part.strip()
                if "-" in part:
                    try:
                        lo, hi = part.split("-", 1)
                        indices.extend(range(int(lo) - 1, int(hi)))
                    except ValueError:
                        continue
                else:
                    try:
                        indices.append(int(part) - 1)
                    except ValueError:
                        continue

            for idx in indices:
                if 0 <= idx < len(games):
                    game = games[idx]
                    if not is_excluded(game.app_id) and game not in selected:
                        selected.append(game)

            _print_success(f"{len(selected)} game(s) selected so far")
            _wait_for_enter()

    console.clear()
    if selected:
        _print_success(f"{len(selected)} game(s) selected")
    else:
        _print_info("No games selected.")
    return selected


# ─── Menu ───────────────────────────────────────────────────────────────────

def _show_home_menu() -> int:
    """Display the home menu and return the user's choice."""
    console.clear()
    console.print()
    console.print(
        Panel.fit(
            f"[bold cyan]{__app_name__}[/] [white]v{__version__}[/]\n"
            "[dim]Steam Proton Optimizer[/]",
            box=box.DOUBLE_EDGE,
        )
    )
    console.print()

    menu_items = [
        ("1", "Scan library & hardware"),
        ("2", "View recommendations (dry-run, no changes)"),
        ("3", "Apply optimizations (creates a backup automatically)"),
        ("4", "Restore a previous backup"),
        ("5", "Refresh local ProtonDB data"),
        ("6", "Manage per-game exceptions"),
        ("7", "Settings"),
        ("0", "Exit"),
    ]

    table = Table(box=box.SIMPLE, show_header=False, pad_edge=False)
    table.add_column("Key", style="bold cyan", width=3)
    table.add_column("Description")
    for key, desc in menu_items:
        table.add_row(key, desc)

    console.print(table)
    console.print()

    choice = Prompt.ask(
        "[bold]Select an option[/]",
        choices=[str(i) for i in range(8)],
        default="0",
    )
    return int(choice)


# ─── Menu Handlers ──────────────────────────────────────────────────────────

def _scan_library_and_hardware() -> None:
    """Menu option 1: scan and display results."""
    _print_header("System Scan")

    with console.status("[bold green]Detecting hardware..."):
        hardware = detect_hardware()

    with console.status("[bold green]Scanning Steam libraries..."):
        games = scan_installed_games()

    with console.status("[bold green]Scanning Proton installations..."):
        protons = scan_proton_versions()

    # Display hardware
    console.print(f"[bold]GPU Vendor:[/] {_gpu_vendor_display(hardware.gpu_vendor)}")
    if hardware.gpu_model:
        console.print(f"[bold]GPU Model:[/] {hardware.gpu_model}")
    console.print()

    for root in find_steam_roots():
        console.print(Text(f"Steam installation: {root}"))
    _report_missing_configs()
    console.print()

    # Display games
    console.print(f"[bold]Installed Games:[/] {len(games)} found")
    if games:
        game_table = Table(box=box.SIMPLE)
        game_table.add_column("AppID", style="dim", width=10)
        game_table.add_column("Name")
        for game in games[:30]:  # Limit display to 30
            game_table.add_row(game.app_id, game.name)
        if len(games) > 30:
            game_table.add_row("...", f"... and {len(games) - 30} more")
        console.print(game_table)

    # Display Proton versions
    if protons:
        console.print(f"\n[bold]Proton Versions:[/] {len(protons)} found")
        proton_table = Table(box=box.SIMPLE)
        proton_table.add_column("Name")
        proton_table.add_column("Type", width=14)
        for pv in protons:
            ptype = "[cyan]Official[/]" if not pv.is_custom else "[yellow]Custom[/]"
            proton_table.add_row(pv.name, ptype)
        console.print(proton_table)
    else:
        _print_warning("No Proton versions detected!")

    # Data dump status
    dump_info = get_dump_info()
    console.print()
    if dump_info:
        _print_info(
            f"ProtonDB data dump found: {dump_info['path']} "
            f"({dump_info['size_mb']} MB, {dump_info['format']})"
        )
    else:
        _print_warning(
            "No ProtonDB data dump found. Place a protondb_data.csv or .json "
            "file in ~/.config/steam-proton-optimizer/data/ to enable recommendations."
        )

    _wait_for_enter()


def _proton_id(rec: GameRecommendation) -> Optional[str]:
    if rec.proton_version:
        return rec.proton_version.internal_name or rec.proton_version.name
    return None


def _final_launch(rec: GameRecommendation, current: str, replace: bool = False) -> Optional[str]:
    """Return the launch options to write, or None to leave them unchanged."""
    if rec.preserve_launch_options:
        return None
    if replace:
        proposed = rec.combined_launch_string
        return normalize_launch(proposed) if proposed else ""
    if not rec.combined_launch_string:
        return None
    return merge_launch_options(
        current,
        rec.combined_launch_string,
        prefer_proposed=rec.forced,
    )


def _show_diff(game: SteamGame, current: str, final: Optional[str],
               current_proton: Optional[str], proposed_proton: Optional[str]) -> None:
    after_launch = current if final is None else final
    after_proton = proposed_proton if proposed_proton is not None else current_proton
    console.print(Text(f"{game.name} ({game.app_id})", style="bold"))
    for line in settings_diff(current, after_launch, current_proton, after_proton).splitlines():
        style = ""
        if line.startswith(("---", "+++", "@@")):
            style = "dim"
        elif line.startswith("-"):
            style = "red"
        elif line.startswith("+"):
            style = "green"
        console.print(Text(line, style=style))
    console.print()


def _view_recommendations() -> None:
    """Menu option 2: select games and show dry-run recommendations."""
    _print_header("Recommendations (Dry Run)")

    dump_info = get_dump_info()
    if not dump_info:
        _print_error("No ProtonDB data dump found. Use option 5 to refresh data first.")
        _wait_for_enter()
        return

    age = get_dump_age_days()
    if age and age > 90:
        months = age // 30
        _print_warning(
            f"ProtonDB data is ~{months} month(s) old. Use option 5 to check for newer data."
        )
        console.print()

    account = _select_account(required=False)
    if account is None and len(get_all_localconfig_paths()) > 1:
        return

    with console.status("[bold green]Scanning..."):
        hardware = detect_hardware()
        games = scan_installed_games(account[0]) if account else scan_installed_games()
        protons = scan_proton_versions(account[0]) if account else scan_proton_versions()

    if not games:
        _print_warning("No installed games detected!")
        _wait_for_enter()
        return

    if not protons:
        _print_warning("No Proton versions detected!")
        _wait_for_enter()
        return

    selected = _select_games(games)
    if not selected:
        return

    context = make_context(hardware, protons)
    console.clear()
    _print_header("Recommendations")
    hardware_str = f"Hardware: [bold]{_gpu_vendor_display(hardware.gpu_vendor)}[/]"
    if hardware.gpu_model:
        hardware_str += f" ({hardware.gpu_model})"
    console.print(hardware_str)

    if context.defaults:
        console.print(Text("System defaults: " + ", ".join(
            f"{k}={v}" for k, v in context.defaults.items()
        )))
    if context.preferred_proton:
        console.print(Text(f"Distro-preferred Proton: {context.preferred_proton}"))
    console.print()

    with console.status("[bold green]Generating recommendations..."):
        results = [(game, build_recommendation(game, context)) for game in selected]

    recommended_count = 0
    skipped_count = 0

    for game, rec in results:
        if rec.skip_reason:
            skipped_count += 1
            console.print(Text(f"Skipped {game.name} ({game.app_id}): {rec.skip_reason}", style="yellow"))
            continue

        table = Table(box=box.SQUARE, title=Text(f"{game.name} ({game.app_id})", style="bold"))
        table.add_column("Setting", style="cyan", width=20)
        table.add_column("Value", style="white")

        if rec.proton_version:
            version_display = f"{rec.proton_version.name} [{rec.proton_version.internal_name}]"
            if rec.fallback_version:
                version_display += " (fallback)"
            table.add_row("Proton", Text(version_display))
        else:
            table.add_row("Proton", "[dim]Keep current setting[/]")

        if rec.preserve_launch_options:
            table.add_row("Launch Options", "[dim]Keep current launch options[/]")
        else:
            table.add_row(
                "Launch Options",
                Text(rec.combined_launch_string or "(no additional launch options recommended)"),
            )

        if rec.forced:
            table.add_row("Source", "Forced (user exception)")
        table.add_row("Confidence", f"{rec.score_confidence:.0%} ({rec.total_reports_scored} reports)")

        if rec.launch_options:
            opts_table = Table(box=box.SIMPLE, show_header=True)
            opts_table.add_column("Option", style="yellow")
            opts_table.add_column("Score")
            opts_table.add_column("Reports")
            for opt in rec.launch_options[:5]:
                label = f"{opt.key}={opt.value}" if opt.kind == "env" else opt.value
                opts_table.add_row(Text(label), f"{opt.score:.3f}", str(opt.source_report_count))
            table.add_row("Top Options", opts_table)

        console.print(table)
        console.print()

        if account:
            current = read_launch_options(game.app_id, account[1])
            if current is None:
                _print_error(f"Could not read current launch options for {game.name}.")
            else:
                try:
                    final = _final_launch(rec, current)
                    _show_diff(
                        game, current, final,
                        read_proton_version(game.app_id, account[2]),
                        _proton_id(rec),
                    )
                except ValueError as e:
                    _print_error(str(e))
        recommended_count += 1

    console.print(Panel(
        f"[bold]Summary[/]\n"
        f"Recommendations shown: {recommended_count}\n"
        f"Skipped: {skipped_count}",
        box=box.ROUNDED,
    ))

    _wait_for_enter()


def _apply_optimizations() -> None:
    """Menu option 3: select games and apply optimizations."""
    _print_header("Apply Optimizations")

    if not _check_steam_closed():
        _wait_for_enter()
        return

    dump_info = get_dump_info()
    if not dump_info:
        _print_error("No ProtonDB data dump found. Use option 5 to refresh data first.")
        _wait_for_enter()
        return

    age = get_dump_age_days()
    if age and age > 90:
        months = age // 30
        _print_warning(
            f"ProtonDB data is ~{months} month(s) old. Use option 5 to check for newer data."
        )
        console.print()

    account = _select_account()
    if account is None:
        _wait_for_enter()
        return
    root, localconfig_path, config_vdf = account

    with console.status("[bold green]Scanning system..."):
        hardware = detect_hardware()
        games = scan_installed_games(root)
        protons = scan_proton_versions(root)

    if not games:
        _print_warning("No installed games detected!")
        _wait_for_enter()
        return

    if not protons:
        _print_warning("No Proton versions detected!")
        _wait_for_enter()
        return

    selected = _select_games(games)
    if not selected:
        return

    context = make_context(hardware, protons)
    recommendations: list[GameRecommendation] = []
    with console.status("[bold green]Generating recommendations..."):
        for game in selected:
            rec = build_recommendation(game, context)
            if rec.skip_reason:
                console.print(Text(
                    f"Skipped {game.name} ({game.app_id}): {rec.skip_reason}",
                    style="yellow",
                ))
            else:
                recommendations.append(rec)

    if not recommendations:
        _print_info("No optimizations available for the selected games.")
        _wait_for_enter()
        return

    snapshot = {
        localconfig_path: localconfig_path.read_bytes(),
        config_vdf: config_vdf.read_bytes(),
    }

    console.print()
    _print_header("Changes Preview")
    console.print(Text(f"Steam account: {localconfig_path}"))
    mode = Prompt.ask(
        "[bold]Launch options: merge with existing settings or replace them?[/]",
        choices=["merge", "replace", "cancel"],
        default="merge",
    )
    if mode == "cancel":
        _print_info("Optimisation cancelled.")
        _wait_for_enter()
        return

    changes: list[tuple[str, Optional[str], Optional[str]]] = []
    shown: list[tuple[SteamGame, str, Optional[str], Optional[str], Optional[str]]] = []
    for rec in recommendations:
        game = rec.game
        current = read_launch_options(game.app_id, localconfig_path)
        if current is None:
            _print_error(f"Could not read current launch options for {game.name}. Aborting.")
            _wait_for_enter()
            return
        try:
            final = _final_launch(rec, current, replace=(mode == "replace"))
        except ValueError as e:
            console.print(Text(f"Skipped {game.name}: {e}", style="yellow"))
            continue

        current_proton = read_proton_version(game.app_id, config_vdf)
        proton = _proton_id(rec)
        _show_diff(game, current, final, current_proton, proton)

        write_launch = final if final is not None and final != current else None
        write_proton = proton if proton is not None and proton != current_proton else None
        if write_launch is not None or write_proton is not None:
            changes.append((game.app_id, write_launch, write_proton))
            shown.append((game, current, write_launch, current_proton, write_proton))

    if not changes:
        _print_info("No changes to apply.")
        _wait_for_enter()
        return

    _print_warning(f"Steam must be closed. {len(changes)} game(s) will be modified.")
    if not Confirm.ask("[bold yellow]Apply these changes?[/]", default=False):
        _print_info("Optimisation cancelled.")
        _wait_for_enter()
        return

    if not Confirm.ask(
        "[bold red]This will modify your Steam configuration. Are you sure?[/]",
        default=False,
    ):
        _print_info("Optimisation cancelled.")
        _wait_for_enter()
        return

    if not _check_steam_closed():
        _wait_for_enter()
        return

    with console.status("[bold green]Creating backup..."):
        summary = f"{len(changes)} game(s) optimised"
        ts = create_backup(summary, extra_paths=[config_vdf, localconfig_path])

    if not ts:
        _print_error(f"Failed to create backup. Aborting. {steam_config.last_error or ''}")
        _wait_for_enter()
        return

    _print_success(f"Backup created: {ts}")

    try:
        with console.status("[bold green]Applying..."):
            apply_changes(changes, localconfig_path, config_vdf, expected=snapshot)
    except Exception as e:
        _print_error(f"Failed to apply changes: {e}")
        _print_info(f"A backup was saved as '{ts}' — you can restore via option 4.")
        _wait_for_enter()
        return

    console.print()
    for game, before, after, before_proton, after_proton in shown:
        console.print(Text(f"{game.name} ({game.app_id})", style="bold"))
        console.print(Text(f"  Launch options before: {before or '(none)'}"))
        console.print(Text(
            f"  Launch options after:  {(after if after is not None else before) or '(none)'}"
        ))
        console.print(Text(f"  Proton before: {before_proton or '(Steam default)'}"))
        console.print(Text(
            f"  Proton after:  {after_proton or before_proton or '(Steam default)'}"
        ))
    _print_success(f"Applied: {len(changes)} game(s)")
    _print_info("Start Steam for changes to take effect.")

    _wait_for_enter()


def _restore_backup() -> None:
    """Menu option 4: list and restore from a backup."""
    _print_header("Restore Backup")

    if not _check_steam_closed():
        _wait_for_enter()
        return

    backups = list_backups()
    if not backups:
        _print_info("No backups found.")
        _wait_for_enter()
        return

    table = Table(box=box.SQUARE)
    table.add_column("#", style="bold cyan", width=3)
    table.add_column("Timestamp", style="bold")
    table.add_column("Summary")
    table.add_column("Files")

    for i, b in enumerate(backups, 1):
        table.add_row(
            str(i),
            b["timestamp"],
            b.get("summary", "N/A"),
            str(b.get("files_backed_up", 0)),
        )

    console.print(table)
    console.print()

    choice = IntPrompt.ask(
        "[bold]Select a backup to restore (0 to cancel)[/]",
        default=0,
    )
    if choice <= 0 or choice > len(backups):
        _print_info("Restore cancelled.")
        _wait_for_enter()
        return

    selected = backups[choice - 1]["timestamp"]
    legacy_mapping: dict[str, Path] = {}

    try:
        legacy = steam_config.legacy_backup_details(selected)
    except (OSError, ValueError) as e:
        _print_error(f"Cannot restore backup {selected}. {e}")
        _wait_for_enter()
        return

    if legacy is not None:
        _print_info("This backup was created by an earlier version of ProtonTune.")
        used: set[Path] = {
            e["target"].resolve() for e in legacy["entries"] if e["target"] is not None
        }
        for entry in legacy["entries"]:
            name = entry["backup"]
            target = entry["target"]
            if target is None:
                available = [
                    p for p in entry["candidates"] if p.resolve() not in used
                ]
                if not available:
                    _print_error(f"No restore destination is available for {name}.")
                    _wait_for_enter()
                    return
                console.print(Text(f"Choose where to restore {name}:", style="bold"))
                for i, path in enumerate(available, 1):
                    console.print(Text(f"  {i}. {path}"))
                answer = Prompt.ask(
                    "[bold]Destination (0 to cancel)[/]",
                    choices=[str(i) for i in range(len(available) + 1)],
                    default="0",
                )
                if answer == "0":
                    _print_info("Restore cancelled.")
                    _wait_for_enter()
                    return
                target = available[int(answer) - 1]
                used.add(target.resolve())
            legacy_mapping[name] = target
            console.print(Text(f"  {name} -> {target}"))

    if not Confirm.ask(
        f"[bold red]Restore backup from {selected}? This will overwrite "
        f"your current Steam configuration.[/]",
        default=False,
    ):
        _print_info("Restore cancelled.")
        _wait_for_enter()
        return

    with console.status("[bold green]Restoring..."):
        if legacy is not None:
            ok = restore_backup(selected, legacy_mapping=legacy_mapping)
        else:
            ok = restore_backup(selected)

    if ok:
        _print_success(f"Backup {selected} restored successfully.")
        _print_info("Start Steam for the restored configuration to take effect.")
    else:
        detail = f" {steam_config.last_error}" if steam_config.last_error else ""
        _print_error(f"Failed to restore backup {selected}.{detail}")

    _wait_for_enter()


def _refresh_protondb_data() -> None:
    """Menu option 5: manage ProtonDB data — download from GitHub or refresh local data."""
    while True:
        _print_header("Refresh ProtonDB Data")

        dump_info = get_dump_info()
        if dump_info:
            _print_info(f"Current data: {dump_info['path']}")
            _print_info(f"Size: {dump_info['size_mb']} MB")
            _print_info(f"Last modified: {dump_info['modified']}")
            if "games" in dump_info:
                _print_info(f"Games indexed: {dump_info['games']}")
        else:
            _print_warning("No ProtonDB data dump found.")

        console.print()
        console.print("[bold]Options:[/]")
        console.print("  [cyan]1[/] Download latest data dump from GitHub (recommended)")
        console.print("  [cyan]2[/] List available dumps on GitHub")
        console.print("  [cyan]3[/] Manage downloaded data")
        console.print("  [cyan]4[/] Show instructions for manual download")
        console.print("  [cyan]0[/] Back to main menu")
        console.print()

        choice = Prompt.ask(
            "[bold]Select an option[/]",
            choices=["0", "1", "2", "3", "4"],
            default="0",
        )

        if choice == "0":
            break

        elif choice == "1":
            # Download latest
            _print_info("Fetching available dumps from GitHub...")
            dumps = list_available_dumps()
            if not dumps:
                _print_error(
                    "Could not fetch dump list from GitHub. "
                    "Check your internet connection and try again, "
                    "or use manual download (option 4)."
                )
                if protondb.last_download_error:
                    _print_error(protondb.last_download_error)
                _wait_for_enter()
                continue

            latest = dumps[0]
            console.print()
            console.print(f"Latest available: [bold]{latest['name']}[/]")
            console.print(f"Size: {latest['size_mb']} MB")
            console.print(f"Source: {latest['url']}")
            console.print()

            if not Confirm.ask(
                "[bold yellow]Download and extract this dump?[/]",
                default=False,
            ):
                _print_info("Download cancelled.")
                _wait_for_enter()
                continue

            if not Confirm.ask(
                f"[bold red]This will download ~{latest['size_mb']} MB. Continue?[/]",
                default=False,
            ):
                _print_info("Download cancelled.")
                _wait_for_enter()
                continue

            with console.status(
                f"[bold green]Downloading and extracting {latest['name']}...[/]"
            ):
                ok = download_and_extract(latest["url"])

            if ok:
                _print_success(
                    f"Successfully downloaded and extracted {latest['name']}!"
                )
                new_info = get_dump_info()
                if new_info:
                    _print_info(f"Games indexed: {new_info.get('games', 'unknown')}")

                # Offer to delete old dump files
                old_files = [f for f in list_dump_files()
                             if new_info and f.resolve() != Path(new_info["path"]).resolve()]
                if old_files:
                    console.print()
                    _print_info(f"Found {len(old_files)} older data file(s):")
                    for f in old_files:
                        size = f.stat().st_size / (1024 * 1024)
                        console.print(f"  [dim]{f.name} ({size:.1f} MB)[/]")
                    if Confirm.ask("[yellow]Delete older data file(s)?[/]", default=False):
                        for f in old_files:
                            if delete_dump_file(f):
                                _print_success(f"Deleted {f.name}")
            else:
                _print_error(
                    "Download or extraction failed. "
                    "Try manual download (option 4)."
                )

            if protondb.last_download_error:

                _print_error(protondb.last_download_error)

            _wait_for_enter()

        elif choice == "2":
            # List available dumps
            _print_info("Fetching available dumps from GitHub...")
            dumps = list_available_dumps()
            if not dumps:
                _print_error(
                    "Could not fetch dump list from GitHub. "
                    "Check your internet connection or use option 4 for manual setup."
                )
                if protondb.last_download_error:
                    _print_error(protondb.last_download_error)
                _wait_for_enter()
                continue

            console.print(f"[bold]Available dumps on GitHub:[/] {len(dumps)}")
            console.print()

            table = Table(box=box.SQUARE)
            table.add_column("Snapshot", style="bold")
            table.add_column("Size", style="cyan")

            for dump in dumps[:20]:  # Show 20 most recent
                table.add_row(dump["name"], f"{dump['size_mb']} MB")

            if len(dumps) > 20:
                table.add_row("...", f"... and {len(dumps) - 20} more")

            console.print(table)
            _wait_for_enter()

        elif choice == "3":
            # Manage downloaded data
            while True:
                _print_header("Manage Downloaded Data")
                files = list_dump_files()
                current_dump = find_dump_file()
                current_name = current_dump.name if current_dump else None

                if not files:
                    _print_info("No data files found.")
                    _wait_for_enter()
                    break

                console.print(f"[bold]Local data files ({len(files)}):[/]")
                console.print()
                table = Table(box=box.SQUARE)
                table.add_column("#", style="bold cyan", width=3)
                table.add_column("File", style="bold")
                table.add_column("Size", style="cyan")
                table.add_column("Status")

                for i, f in enumerate(files, 1):
                    size = f.stat().st_size / (1024 * 1024)
                    status = "[green]active[/]" if f.name == current_name else "[dim]inactive[/]"
                    table.add_row(str(i), f.name, f"{size:.1f} MB", status)

                console.print(table)
                console.print()
                console.print("  [cyan]1-9[/] Delete specific file")
                console.print("  [cyan]a[/] Delete all inactive files")
                console.print("  [cyan]0[/] Back")
                console.print()

                choice2 = Prompt.ask("[bold]Select[/]", default="0").strip().lower()

                if choice2 == "0":
                    break
                elif choice2 == "a":
                    inactive = [f for f in files if f.name != current_name]
                    if not inactive:
                        _print_info("No inactive files to delete.")
                    elif Confirm.ask(f"Delete {len(inactive)} inactive file(s)?", default=False):
                        for f in inactive:
                            delete_dump_file(f)
                        _print_success(f"Deleted {len(inactive)} file(s)")
                else:
                    try:
                        idx = int(choice2) - 1
                        if 0 <= idx < len(files):
                            f = files[idx]
                            if f.name == current_name:
                                _print_warning("Cannot delete the active data file.")
                            elif Confirm.ask(f"Delete {f.name}?", default=False):
                                delete_dump_file(f)
                                _print_success(f"Deleted {f.name}")
                    except ValueError:
                        pass

                _wait_for_enter()

        elif choice == "4":
            # Manual instructions
            console.print()
            console.print(
                "ProtonTune uses data from [bold]ProtonDB[/] (ODbL-licensed).\n"
                "The official data dumps are hosted on GitHub.\n\n"
                "[bold]Option A: Let ProtonTune download it automatically[/]\n"
                "  Select option 1 from this menu.\n\n"
                "[bold]Option B: Download manually[/]\n"
                "  1. Visit: [bold cyan]https://github.com/bdefore/protondb-data\n"
                "     blob/master/reports/[/]\n"
                "  2. Download the [bold]latest[/] reports_*.tar.gz file\n"
                "     (e.g., reports_jul1_2026.tar.gz, ~60 MB)\n"
                "  3. Extract it to:\n"
                "     [bold]~/.config/steam-proton-optimizer/data/[/]\n"
                "  4. The extracted archive normally contains [bold]reports_piiremoved.json[/].\n"
                "     Older per-game [bold]reports/[/] directories are also supported.\n\n"
                "[bold]Note:[/] The data is provided under the Open Database License\n"
                "(ODbL). You're free to use it for any purpose, as long as you\n"
                "attribute ProtonDB and share-alike any derived databases."
            )
            console.print()

            # Check if manual file was placed
            if Confirm.ask("[bold]Check for data files now?[/]", default=True):
                new_info = get_dump_info()
                if new_info:
                    _print_success(f"Found: {new_info['path']}")
                    if "games" in new_info:
                        _print_info(f"Games indexed: {new_info['games']}")
                else:
                    _print_error(
                        "Still not found. Download and extract the tar.gz "
                        "to ~/.config/steam-proton-optimizer/data/"
                    )

            _wait_for_enter()


def _manage_exceptions() -> None:
    """Menu option 6: manage per-game exceptions."""
    while True:
        _print_header("Per-Game Exceptions")
        exceptions = load_exceptions()

        excludes = exceptions.get("exclude", [])
        forced_opts = exceptions.get("force_options", {})
        forced_proton = exceptions.get("force_proton", {})
        always_add = exceptions.get("always_add", "")

        console.print(f"[bold]Personal always-add:[/] [green]{always_add or '(none)'}[/]")
        console.print(f"[bold]Excluded games:[/] {len(excludes)}")
        console.print(f"[bold]Forced launch options:[/] {len(forced_opts)}")
        console.print(f"[bold]Forced Proton versions:[/] {len(forced_proton)}")
        console.print()

        # Show current exceptions
        if excludes:
            console.print("[bold]Excluded AppIDs:[/]")
            for eid in excludes:
                console.print(f"  {eid}")
            console.print()

        if forced_opts:
            console.print("[bold]Forced Launch Options:[/]")
            for aid, opts in forced_opts.items():
                console.print(f"  [cyan]{aid}[/]: {opts}")
            console.print()

        if forced_proton:
            console.print("[bold]Forced Proton Versions:[/]")
            for aid, pname in forced_proton.items():
                console.print(f"  [cyan]{aid}[/]: {pname}")
            console.print()

        # Submenu
        console.print("[bold]Options:[/]")
        console.print("  [cyan]1[/] Set personal always-add (applied to every game)")
        console.print("  [cyan]2[/] Add exclusion")
        console.print("  [cyan]3[/] Remove exclusion")
        console.print("  [cyan]4[/] Force launch options for an AppID")
        console.print("  [cyan]5[/] Force Proton version for an AppID")
        console.print("  [cyan]6[/] Clear forced options for an AppID")
        console.print("  [cyan]0[/] Back to main menu")
        console.print()

        choice = Prompt.ask(
            "[bold]Select an option[/]",
            choices=["0", "1", "2", "3", "4", "5", "6"],
            default="0",
        )

        if choice == "0":
            break
        elif choice == "1":
            current = get_always_add()
            console.print(f"[dim]Current: [green]{current or '(none)'}[/][/]")
            new_val = Prompt.ask("[bold]Always-add[/] (type new value, empty = clear)")
            if set_always_add(new_val.strip()):
                if new_val.strip():
                    _print_success(f"Always-add set to: {new_val.strip()}")
                else:
                    _print_success("Always-add cleared")
            else:
                _print_error("Failed to save")
        elif choice == "2":
            app_id = Prompt.ask("[bold]Enter AppID to exclude[/]")
            if add_exclusion(app_id):
                _print_success(f"Excluded {app_id}")
            else:
                _print_error("Failed to add exclusion")
        elif choice == "3":
            app_id = Prompt.ask("[bold]Enter AppID to un-exclude[/]")
            if remove_exclusion(app_id):
                _print_success(f"Removed exclusion for {app_id}")
            else:
                _print_error("Failed to remove exclusion")
        elif choice == "4":
            app_id = Prompt.ask("[bold]Enter AppID[/]")
            opts = Prompt.ask("[bold]Launch options to force (enter raw string)[/]")
            if set_forced_options(app_id, opts):
                _print_success(f"Forced options set for {app_id}")
            else:
                _print_error("Failed to set forced options")
        elif choice == "5":
            app_id = Prompt.ask("[bold]Enter AppID[/]")
            protons = scan_proton_versions()
            if protons:
                console.print("\n[bold]Available Proton versions:[/]")
                for pv in protons:
                    console.print(f"  {pv.name}")
                console.print()
            pname = Prompt.ask("[bold]Proton version name[/]")
            resolved = resolve_proton(protons, pname)
            if resolved is None:
                _print_error(f"'{pname}' does not match an installed Proton version.")
            elif set_forced_proton(app_id, resolved.internal_name):
                _print_success(f"Forced Proton set for {app_id}: {resolved.internal_name}")
            else:
                _print_error("Failed to set forced Proton")
        elif choice == "6":
            app_id = Prompt.ask("[bold]Enter AppID to clear forced options for[/]")
            ok1 = set_forced_options(app_id, "")
            ok2 = set_forced_proton(app_id, "")
            if ok1 and ok2:
                _print_success(f"Cleared forced settings for {app_id}")
            elif ok1 or ok2:
                cleared = "options" if ok1 else "Proton"
                _print_warning(f"Only cleared forced {cleared} for {app_id}")
            else:
                _print_error("Failed to clear forced settings")

        _wait_for_enter()


def _settings_menu() -> None:
    """Menu option 7: settings management."""
    while True:
        _print_header("Settings")
        settings = load_settings()

        table = Table(box=box.SQUARE)
        table.add_column("#", style="bold cyan", width=3)
        table.add_column("Setting")
        table.add_column("Value", style="bold yellow")

        items = [
            ("1", "Max backups to keep", str(settings.get("max_backups", 20))),
            ("2", "Min reports for recommendation", str(settings.get("min_reports_for_recommendation", 3))),
            ("3", "Confidence threshold", f"{settings.get('confidence_threshold', 0.3):.0%}"),
        ]
        for num, label, val in items:
            table.add_row(num, label, val)

        console.print(table)
        console.print("  [cyan]0[/] Back to main menu")
        console.print()

        choice = Prompt.ask(
            "[bold]Select a setting to change[/]",
            choices=["0", "1", "2", "3"],
            default="0",
        )

        if choice == "0":
            break
        elif choice == "1":
            val = IntPrompt.ask("[bold]Max backups[/]", default=settings["max_backups"])
            saved = update_setting("max_backups", max(1, val))
            if saved:
                _print_success(f"max_backups set to {max(1, val)}")
            else:
                _print_error("Failed to save settings")
        elif choice == "2":
            val = IntPrompt.ask(
                "[bold]Min reports[/]",
                default=settings["min_reports_for_recommendation"],
            )
            saved = update_setting("min_reports_for_recommendation", max(1, val))
            if saved:
                _print_success(f"min_reports set to {max(1, val)}")
            else:
                _print_error("Failed to save settings")
        elif choice == "3":
            val = Prompt.ask(
                "[bold]Confidence threshold (0.0 - 1.0)[/]",
                default=str(settings["confidence_threshold"]),
            )
            try:
                fval = float(val)
                if not 0.0 <= fval <= 1.0:
                    raise ValueError
                if update_setting("confidence_threshold", fval):
                    _print_success(f"confidence_threshold set to {fval:.0%}")
                else:
                    _print_error("Failed to save settings")
            except ValueError:
                _print_error("Invalid number; enter a value from 0.0 to 1.0")

        _wait_for_enter()


# ─── Main Loop ──────────────────────────────────────────────────────────────

def main() -> None:
    """Run the ProtonTune interactive CLI."""
    ensure_config_dir()

    # Quick check: whether we're in a terminal
    if not sys.stdout.isatty():
        _err.print("ProtonTune requires an interactive terminal.")
        sys.exit(1)

    while True:
        try:
            choice = _show_home_menu()
            if choice == 0:
                console.print("\n[bold cyan]Goodbye![/] 🎮\n")
                break
            elif choice == 1:
                _scan_library_and_hardware()
            elif choice == 2:
                _view_recommendations()
            elif choice == 3:
                _apply_optimizations()
            elif choice == 4:
                _restore_backup()
            elif choice == 5:
                _refresh_protondb_data()
            elif choice == 6:
                _manage_exceptions()
            elif choice == 7:
                _settings_menu()
        except KeyboardInterrupt:
            console.print("\n\n[bold yellow]Interrupted. Exiting.[/]")
            break
        except ConfigFileError as e:
            _print_error(f"{e}\nFix or move this file, then try again. The file was not changed.")
            _wait_for_enter()
        except Exception as e:
            _print_error(f"Unexpected error: {e}")
            console.print(f"\n[dim]{traceback.format_exc()}[/]")
            _wait_for_enter()


if __name__ == "__main__":
    main()
