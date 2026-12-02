"""Explicit coordinate disclosure, secret-safe key input and batch route recovery."""

from __future__ import annotations

import getpass
import itertools
import math
import os
import shutil
import time
import warnings
from collections.abc import Callable
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

from travelmap import itinerary, routes
from travelmap.itinerary_guidance import choose
from travelmap.manual_routes import names_for, run_manual
from travelmap.mapdata import atomic_json, read_json
from travelmap.reporting import progress_label
from travelmap.terminal import (
    MessageKind,
    Navigation,
    action_prompt,
    activity,
    clear_status,
    confirm_action,
    edit_input,
    emit,
    inert_text,
    interactive_display,
    restore_overview,
    style_text,
    wait_for_reading,
)
from travelmap.ui_text import text
from travelmap.workspace import plan_workspace

_rail_retry_at = 0.0


def echo(value: str, *, kind: MessageKind = MessageKind.INFO) -> None:
    emit(inert_text(value), kind=kind)


class RouteProgress:
    """Keep interactive acquisition updates on one terminal line."""

    def __init__(self, report: Callable[[str], None]) -> None:
        self.report = report
        self.started = time.monotonic()
        self.last_report = 0.0
        self.frames = itertools.cycle("|/-\\")
        self.interactive = interactive_display()
        self.visible = False

    def update(self, message: str, *, force: bool = False) -> None:
        message = inert_text(message)
        now = time.monotonic()
        label = progress_label(
            message,
            now - self.started,
            show_pause_hint=not self.interactive,
            compact=self.interactive and shutil.get_terminal_size().columns < 60,
        )
        if self.interactive:
            activity(f"{next(self.frames)} {label}", preformatted=True)
            self.visible = True
        elif force or now - self.last_report >= 5:
            self.report(label)
            self.last_report = now

    def finish(self) -> None:
        if not self.interactive or not self.visible:
            return
        clear_status()
        self.visible = False


def read_secret(env_name: str = "OPENROUTESERVICE_API_KEY") -> str | None:
    configured = os.environ.get(env_name)
    if configured:
        return configured
    clear_status()
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            value = getpass.getpass(
                style_text(
                    "? " + inert_text(text("Session-only OpenRouteService API key (hidden): ")),
                    MessageKind.QUESTION,
                    err=True,
                )
            )
        if value.strip().lower() in ("", "back", "/back"):
            return None
        if value.strip().lower() == "/exit":
            raise Navigation("pause")
        return value
    except KeyboardInterrupt:
        return None
    except (getpass.GetPassWarning, EOFError, OSError):
        echo("Hidden key input is unavailable. Use a regular terminal or local route files.")
        return None


def select_subset(
    segments: list[dict[str, Any]], trip: dict[str, Any]
) -> list[dict[str, Any]] | None:
    lookup = {s["properties"]["sequence"]: s for s in segments}
    while True:
        echo("Available unresolved journeys:")
        for segment in segments:
            echo(names_for(trip, segment))
        value = edit_input("Enter connection numbers separated by spaces, or all", default="all")
        if value is None:
            return None
        answer = value.strip().lower()
        if answer == "all":
            return segments
        try:
            indices = [int(v) for v in answer.split()]
            if (
                not indices
                or len(indices) != len(set(indices))
                or any(v not in lookup for v in indices)
            ):
                raise ValueError
            return [lookup[v] for v in indices]
        except ValueError:
            echo(
                "Choose displayed unresolved numbers exactly once, all, or pause.",
                kind=MessageKind.ERROR,
            )


def undo_approximations(root: Path, trip: dict[str, Any], segments: list[dict[str, Any]]) -> None:
    selected = select_subset(segments, trip)
    if selected is None:
        return
    echo(f"Undo straight-line choices for {len(selected)} connections.")
    echo("Valid saved service routes and local assignments are kept and checked again.")
    if confirm_action("undo", "Undo these straight-line choices") == "undo":
        routes.clear_choices(root, [routes.segment_key(trip, s) for s in selected])
        echo(
            "Choices cleared. Missing routes can now be acquired or supplied locally.",
            kind=MessageKind.SUCCESS,
        )


def reset_rail_overrides(root: Path, trip: dict[str, Any], segments: list[dict[str, Any]]) -> None:
    selected = select_subset(segments, trip)
    if selected:
        routes.clear_choices(root, [routes.segment_key(trip, s) for s in selected])


def rail_cooldown(header: str | None) -> float:
    delay = 60.0
    if header:
        try:
            if header.isascii() and header.isdecimal():
                delay = float(header)
            else:
                retry_date = parsedate_to_datetime(header)
                if retry_date.tzinfo is not None:
                    delay = retry_date.timestamp() - time.time()
        except (ValueError, TypeError, OSError, OverflowError):
            pass
    return time.monotonic() + (max(60.0, delay) if math.isfinite(delay) else 60.0)


def acquire_rail(
    root: Path,
    trip: dict[str, Any],
    segments: list[dict[str, Any]],
    opener: Any,
    retry_at: float,
    *,
    request_delay_s: float,
) -> float:
    if time.monotonic() < retry_at:
        echo("The rail service is cooling down. Use local routes or try again later.")
        return retry_at
    targets = select_subset(segments, trip)
    if not targets:
        return retry_at
    echo(f"OpenRailRouting endpoint: {routes.RAIL_ENDPOINT}")
    echo("The returned line is an estimated path along the tracks.")
    for segment in targets:
        echo(f"{names_for(trip, segment)}: sends {routes.endpoints(trip, segment)}")
    if (
        action_prompt(
            "Use this OpenRailRouting endpoint for these connections?",
            (("back", "Decline"), ("agree", "Agree and send")),
            default="back",
        )
        != "agree"
    ):
        return retry_at
    resolved, _ = routes.resolve(root, trip)
    vertices = sum(len(record["coordinates"]) for record in resolved.values())
    progress = RouteProgress(lambda message: echo(message, kind=MessageKind.ACTIVITY))
    interval = max(1.0, request_delay_s)
    last_request = None
    try:
        for index, segment in enumerate(targets, start=1):
            if last_request is not None:
                delay = interval - (time.monotonic() - last_request)
                if delay > 0:
                    time.sleep(delay)
            name = names_for(trip, segment)
            progress.update(f"Rail request {index} of {len(targets)}: {name}", force=True)
            last_request = time.monotonic()
            try:
                record = routes.fetch_rail(trip, segment, opener, progress.update)
                vertices += len(record["coordinates"])
                if vertices > routes.MAX_TOTAL_VERTICES:
                    echo(
                        "Route geometry exceeds the trip limit. Saved routes are preserved.",
                        kind=MessageKind.ERROR,
                    )
                    break
                routes.save_provider(root, record)
                progress.update(f"Saved rail route for {name}", force=True)
            except routes.ProviderError as exc:
                echo(f"{name}: {exc}", kind=MessageKind.ERROR)
                if exc.category in ("quota", "connection"):
                    return rail_cooldown(exc.retry_after)
    finally:
        progress.finish()
    return retry_at


def run_routing(root: Path, trip: dict[str, Any], opener: Any = None) -> str:
    global _rail_retry_at

    opts = routes.settings(root)
    secret: str | None = None
    error_path = plan_workspace(root).metadata_dir / "route-errors.json"
    errors = (
        read_json(error_path, routes.MAX_BYTES).get("errors", {}) if error_path.exists() else {}
    )
    last_request = 0.0
    try:
        first_overview = True
        while True:
            if not first_overview:
                restore_overview(4, str(root))
            first_overview = False
            echo("Complete any missing routes between your stops.")
            echo("Use local route files, the routing service, or approximate straight lines.")
            resolution_notes: list[str] = []
            resolved, missing = routes.resolve(root, trip, resolution_notes.append)
            total_routes = len(itinerary.parts(trip, "segment"))
            echo(f"Routes: {total_routes} total, {len(resolved)} ready, {len(missing)} open.")
            source_labels = {
                "manual": "your route file",
                "embedded": "itinerary line",
                "provider": "saved routing-service result",
                "direct": "approximate straight line",
                "zero": "same location",
            }
            for segment in itinerary.parts(trip, "segment"):
                record = resolved.get(routes.segment_key(trip, segment))
                status = f"ready ({source_labels[record['source']]})" if record else "needs a route"
                if record and record.get("estimated_track_path") is True:
                    snaps = record["snapped_waypoints"]
                    start, end = record["endpoints"]
                    status = (
                        "ready (estimated OpenRailRouting path, "
                        f"snaps {routes.metres(start, snaps[0]):.0f} m / "
                        f"{routes.metres(end, snaps[1]):.0f} m)"
                    )
                echo(f"{names_for(trip, segment)}: {status}")
            approximations = [
                s
                for s in itinerary.parts(trip, "segment")
                if resolved.get(routes.segment_key(trip, s), {}).get("source") == "direct"
            ]
            if approximations:
                echo(
                    f"{len(approximations)} routes use approximate straight lines; "
                    "distance is unknown."
                )
            if resolution_notes:
                for note in resolution_notes:
                    echo(note, kind=MessageKind.WARNING)
            rail_targets = []
            rail_overrides = []
            if opts["openrailrouting_demo"] and opts["enabled"]:
                saved = routes.load_choices(root)["profiles"]
                for segment in itinerary.parts(trip, "segment"):
                    key = routes.segment_key(trip, segment)
                    if not routes.rail_eligible(segment, opts, None):
                        continue
                    if saved.get(key) in routes.PROFILES:
                        rail_overrides.append(segment)
                    elif routes.rail_eligible(segment, opts, saved.get(key)) and segment in missing:
                        rail_targets.append(segment)
            if not missing:
                echo("All routes are ready.", kind=MessageKind.SUCCESS)
                if interactive_display() or approximations or rail_overrides:
                    answer = action_prompt(
                        "Continue to Poster design?",
                        (
                            ("done", "Continue"),
                            *(
                                ((("review", "Review/undo straight-line choices"),))
                                if approximations
                                else ()
                            ),
                            *(
                                (
                                    (
                                        "reset-rail",
                                        "Clear a saved road choice for a train connection",
                                    ),
                                )
                                if rail_overrides
                                else ()
                            ),
                            ("back", "Back"),
                            ("pause", "Save and exit"),
                        ),
                        default="done",
                    )
                    if answer == "reset-rail":
                        reset_rail_overrides(root, trip, rail_overrides)
                        continue
                    if answer == "review":
                        undo_approximations(root, trip, approximations)
                        continue
                    if answer in ("done", "back", "pause"):
                        return answer
                    echo(
                        "Choose Continue, Review/undo straight-line choices, "
                        "Back, or Save and exit."
                    )
                    continue
                return "done"
            not_found = [
                s for s in missing if errors.get(routes.segment_key(trip, s)) == "not-found"
            ]
            if not_found:
                echo(f"Previously not found by the service: {len(not_found)} open routes.")
            road_candidates = [s for s in missing if s not in rail_targets]
            road_targets = [
                s for s in road_candidates if s["properties"]["transport_mode"] in opts["modes"]
            ]
            retry_targets = [s for s in road_targets if s in not_found]
            actions = []
            options = []

            if opts["openrailrouting_demo"] and opts["enabled"]:
                if rail_targets:
                    actions.append("rail")
                    options.append("Find open train routes with OpenRailRouting")
                if rail_overrides:
                    actions.append("reset-rail")
                    options.append("Clear a saved road routing choice for a train connection")
            if road_targets and opts["enabled"]:
                actions.append("acquire")
                options.append("Find open routes with routing service")
            actions.extend(("local", "direct"))
            options.extend(
                (
                    "Supply local route files",
                    "Use approximate straight lines",
                )
            )
            if retry_targets and opts["enabled"]:
                actions.extend(("retry-cycling", "retry-walking"))
                options.extend(
                    (
                        "Cycling retry for route-not-found journeys",
                        "Walking retry for route-not-found journeys",
                    )
                )
            if approximations:
                actions.append("review")
                options.append("Review/undo straight-line choices")
            actions.extend(("help", "back", "menu", "pause"))
            options.extend(("Help", "Back", "Menu", "Save and exit"))
            chosen = choose(
                options,
                "Complete your routes",
                back_index=actions.index("back"),
                pause_index=actions.index("pause"),
            )
            if chosen is None:
                return "back"
            action = actions[chosen]
            if action == "pause":
                return "pause"
            if action == "back":
                return "back"
            if action == "menu":
                return "menu"
            if action == "rail":
                _rail_retry_at = acquire_rail(
                    root,
                    trip,
                    rail_targets,
                    opener,
                    _rail_retry_at,
                    request_delay_s=opts["request_delay_s"],
                )
                continue
            if action == "reset-rail":
                reset_rail_overrides(root, trip, rail_overrides)
                continue
            if action == "review":
                undo_approximations(root, trip, approximations)
                continue
            if action == "help":
                echo(
                    "Journey geometry comes from assigned files, valid embedded lines or "
                    "matching provider caches first."
                )
                emit()
                echo(
                    "Acquisition sends selected endpoint coordinates to OpenRouteService. A key "
                    "is used only in this session; it is never saved."
                )
                emit()
                echo(
                    "Cycling/walking are offered only for genuine route-not-found failures; "
                    "quota/auth/server errors have their own recovery. Local files or pause are "
                    "always available."
                )
                emit()
                echo(
                    "Provider account: https://account.heigit.org/ ; sign in/register yourself, "
                    "open the dashboard/API keys, create/copy a key."
                )
                emit()
                echo("Provider limits: https://openrouteservice.org/restrictions/")
                wait_for_reading()
                continue
            if action == "local":
                outcome = run_manual(root, trip, step=4)
                if outcome in ("pause", "menu"):
                    return outcome
                continue
            retry_not_found = action in ("retry-cycling", "retry-walking")
            candidates = missing
            excluded = 0
            if retry_not_found:
                candidates = retry_targets
                excluded = sum(s in not_found for s in road_candidates) - len(retry_targets)
            elif action == "acquire":
                candidates = road_targets
                excluded = len(road_candidates) - len(road_targets)
            if excluded:
                echo(
                    f"{excluded} route(s) skipped because their recorded mode is not "
                    "enabled in map.routing.modes."
                )
            targets = candidates
            if (
                action in ("acquire", "retry-cycling", "retry-walking", "direct")
                and len(candidates) > 1
            ):
                scope = choose(
                    (
                        "Use straight lines for all open connections"
                        if action == "direct"
                        else "Find all matching routes",
                        "Choose a subset",
                        "Back",
                    ),
                    "Which connections should use this route strategy?",
                    back_index=2,
                )
                if scope is None or scope == 2:
                    continue
                if scope == 1:
                    selected = select_subset(candidates, trip)
                    if selected is None:
                        continue
                    targets = selected
            if not targets:
                echo(
                    "No matching unresolved journeys in this subset. Choose another "
                    "subset or local files."
                )
                continue
            if action == "direct":
                echo(f"Use straight lines for {len(targets)} connections:")
                for segment in targets:
                    echo(names_for(trip, segment))
                echo(
                    "Straight lines approximate these connections. Travel distance will be unknown."
                )
                if (
                    confirm_action("direct", "Use straight lines for these connections")
                    .strip()
                    .lower()
                    == "direct"
                ):
                    for segment in targets:
                        routes.save_choice(
                            root, routes.segment_key(trip, segment), "direct", trip=trip
                        )
                continue
            selected_profiles = {}
            profiles_cancelled = False
            for segment in targets:
                key = routes.segment_key(trip, segment)
                profile = (
                    "cycling-regular"
                    if action == "retry-cycling"
                    else "foot-walking"
                    if action == "retry-walking"
                    else routes.profile_for(segment, opts)
                )
                if profile is None:
                    echo(
                        names_for(trip, segment)
                        + (
                            ": this recorded mode has no default provider profile. Any "
                            "acquired road route would be an approximation; recorded "
                            "mode is retained."
                        )
                    )
                    approximation = choose(
                        (
                            "Driving approximation",
                            "Cycling approximation",
                            "Walking approximation",
                            "Local files/pause",
                        ),
                        "Choose explicitly for this connection:",
                    )
                    if approximation is None or approximation == 3:
                        profiles_cancelled = True
                        break
                    profile = routes.PROFILES[approximation]
                selected_profiles[key] = profile
            if profiles_cancelled:
                continue
            emit()
            echo("Provider destination: " + routes.PROVIDER)
            for segment in targets:
                echo(
                    names_for(trip, segment)
                    + (
                        f": sends {routes.endpoints(trip, segment)} using "
                        f"{selected_profiles[routes.segment_key(trip, segment)]}; "
                        f"recorded mode is unchanged."
                    )
                )
            emit()
            if (
                confirm_action("send", "Send these coordinates to OpenRouteService", default="send")
                .strip()
                .lower()
                != "send"
            ):
                continue
            if secret is None:
                echo(
                    "For an API key, sign in or register at https://account.heigit.org/, "
                    "then create and copy a key from your dashboard."
                )
                echo("Paste it at the hidden prompt. The key is used only for this session.")
                echo("Leave the key blank, type /back, or press Ctrl-C to return to Routes.")
                echo("Type /exit to save and exit.")
                secret = read_secret(opts["api_key_env"])
            if secret is None:
                echo("No request sent. Returned to Routes.")
                continue
            completed = len(resolved)
            batch_succeeded = 0
            failures: list[tuple[dict[str, Any], str]] = []
            progress = RouteProgress(lambda message: echo(message, kind=MessageKind.ACTIVITY))
            try:
                for index, segment in enumerate(targets, start=1):
                    key = routes.segment_key(trip, segment)
                    profile = selected_profiles[key]
                    while (
                        last_request and time.monotonic() - last_request < opts["request_delay_s"]
                    ):
                        wait = opts["request_delay_s"] - (time.monotonic() - last_request)
                        progress.update(
                            f"Waiting between requests; {completed} routes ready, "
                            f"{total_routes - completed} open."
                        )
                        time.sleep(min(1, wait))
                    progress.update(
                        f"Request {index} of {len(targets)}: {names_for(trip, segment)}",
                        force=True,
                    )
                    last_request = time.monotonic()
                    try:
                        assert secret is not None
                        record = routes.fetch(
                            trip, segment, profile, opts, secret, opener, progress.update
                        )
                        routes.save_provider(root, record)
                        routes.save_choice(root, key, profile, trip=trip)
                        errors.pop(key, None)
                        completed += 1
                        batch_succeeded += 1
                        progress.update(
                            f"Saved route {batch_succeeded} of {len(targets)}; "
                            f"{total_routes - completed} routes open.",
                            force=True,
                        )
                    except routes.ProviderError as exc:
                        errors[key] = exc.category
                        failures.append((segment, str(exc)))
                        progress.update(f"{names_for(trip, segment)}: {exc}", force=True)
                        if exc.category == "auth":
                            secret = None
                        atomic_json(error_path, {"schema_version": 1, "errors": errors})
                        if exc.category != "not-found":
                            break
                    atomic_json(error_path, {"schema_version": 1, "errors": errors})
            finally:
                progress.finish()
            for segment, message in failures:
                echo(names_for(trip, segment) + ": " + message, kind=MessageKind.ERROR)
            echo(
                f"Routing service finished: {batch_succeeded} routes saved; "
                f"{total_routes - completed} remain open."
            )
            failed_routes = [segment for segment, _ in failures]
            not_found_routes = [
                segment
                for segment in failed_routes
                if errors.get(routes.segment_key(trip, segment)) == "not-found"
            ]
            if not_found_routes and opts["direct_policy"] == "direct":
                echo(
                    "map.routing.unreachable is set to direct. Confirm before replacing "
                    "unfound routes with straight lines; distances remain unknown."
                )
                if (
                    confirm_action("direct", "Use straight lines for routes not found")
                    .strip()
                    .lower()
                    == "direct"
                ):
                    for segment in not_found_routes:
                        routes.save_choice(
                            root, routes.segment_key(trip, segment), "direct", trip=trip
                        )
    finally:
        secret = None
