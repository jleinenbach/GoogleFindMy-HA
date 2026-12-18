# custom_components/googlefindmy/login_app.py
"""Run the login app from the config flow: "Sign in with Google".

On Home Assistant OS and Supervised, the login app (``googlefindmy_login``) does
the browser sign-in. Used by hand it takes a repository, an install, a start, a
viewer and an import. This module does those steps from "Add integration":

1. find the app in the store, adding its repository when no repository has it,
2. install or update it, and start it for a fresh sign-in,
3. send the user to the app's page, where Google's sign-in opens,
4. wait until the app has stopped, then take the bundle it wrote to ``/share``:
   it is read and deleted at once, and kept in memory until it is imported,
5. put the app back as it was, or remove it again when the user asked for that.

Importing the bundle stays with the config flow's existing path for bundles found
on disk. Home Assistant's own ``AddonManager`` does the Supervisor calls, as in
the MQTT, Matter and Z-Wave JS flows.

Everything from ``homeassistant.components.hassio`` is imported inside functions:
it must not become a dependency on installations without a Supervisor.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Callable, Coroutine, Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

import voluptuous as vol
from homeassistant import data_entry_flow
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import FlowResult
from homeassistant.exceptions import HomeAssistantError

if TYPE_CHECKING:
    from homeassistant.components.hassio import AddonManager

    from .discovery import _SecretsScanResult

_LOGGER = logging.getLogger(__name__)

FIELD_REMOVE_APP: Final = "remove_app"
FIELD_USE_SIGN_IN: Final = "use_sign_in"

LOGIN_APP_NAME: Final = "Google Find My Device login"
LOGIN_APP_REPOSITORY: Final = "https://github.com/BSkando/GoogleFindMy-HA"
# The Supervisor puts a hash of the repository in front; a local copy has "local".
LOGIN_APP_SLUG: Final = "googlefindmy_login"
# First version without a remote desktop.
LOGIN_APP_MIN_VERSION: Final = "0.2.0"

# Below this, Chromium can push a small host into swapping. Measured in the app:
# about 320 MB at the first sign-in page; the pages after it need more.
MIN_AVAILABLE_MEMORY_MIB: Final = 600

_POLL_SECONDS: Final = 3.0
# A state read during a restart of the Supervisor can be wrong once.
_STOPPED_READS: Final = 2
_START_GRACE_SECONDS: Final = 60.0
# The app gives up earlier on its own; this only ends a run that hangs.
_LOGIN_TIMEOUT_SECONDS: Final = 30 * 60
# How long a sign-in whose setup was not finished can still be used.
_FINISHED_SECONDS: Final = 60 * 60

# The run that owns the app, the lock for changing the app, and the last sign-in
# that no entry was created from yet. In memory only.
_DATA_OWNER: Final = "googlefindmy_login_owner"
_DATA_LOCK: Final = "googlefindmy_login_lock"
_DATA_FINISHED: Final = "googlefindmy_login_finished"


class LoginAppError(HomeAssistantError):  # type: ignore[misc]
    """A step failed; ``reason`` is an error key of the config flow."""

    def __init__(self, reason: str, message: str) -> None:
        """Keep the translation key next to the log message."""
        super().__init__(message)
        self.reason = reason


def login_app_supported(hass: HomeAssistant | None) -> bool:
    """Return whether this installation can run apps."""
    components = getattr(getattr(hass, "config", None), "components", None)
    return components is not None and "hassio" in components


def available_memory_mib(meminfo: Path = Path("/proc/meminfo")) -> int | None:
    """Return the host's available memory, ``None`` when unknown. Blocking."""
    try:
        for line in meminfo.read_text(encoding="ascii").splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) // 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


def frontend_base_url(hass: HomeAssistant) -> str | None:
    """Return the address the user's browser has Home Assistant open at.

    The frontend follows only an absolute address from a flow. It names its own
    origin in a header of every flow request, the same one core uses for OAuth
    redirects; the configured address is the fallback.
    """
    from homeassistant.components.http import current_request  # noqa: PLC0415
    from homeassistant.helpers.config_entry_oauth2_flow import (  # noqa: PLC0415
        HEADER_FRONTEND_BASE,
    )
    from homeassistant.helpers.network import (  # noqa: PLC0415
        NoURLAvailableError,
        get_url,
    )

    request = current_request.get()
    if request is not None and (base := request.headers.get(HEADER_FRONTEND_BASE)):
        return str(base).rstrip("/")
    try:
        return str(get_url(hass, prefer_external=True)).rstrip("/")
    except NoURLAvailableError:
        return None


def app_page_path(hass: HomeAssistant, slug: str) -> str:
    """Return the path of the app's page (OPEN WEB UI) in this frontend."""
    panels = hass.data.get("frontend_panels")
    if isinstance(panels, dict) and "app" in panels:
        return f"/app/{slug}"
    return f"/hassio/ingress/{slug}"


def finished_sign_in(hass: HomeAssistant) -> tuple[Path, _SecretsScanResult] | None:
    """Return a sign-in whose setup was not finished, for example a closed tab."""
    data = getattr(hass, "data", None)
    found = data.get(_DATA_FINISHED) if isinstance(data, dict) else None
    if found is None:
        return None
    bundle, finished_at = found
    if time.monotonic() - finished_at > _FINISHED_SECONDS:
        forget_finished_sign_in(hass)
        return None
    return bundle  # type: ignore[no-any-return]


@callback  # type: ignore[untyped-decorator]
def forget_finished_sign_in(hass: HomeAssistant | None) -> None:
    """Drop the kept sign-in: it was imported, declined or is too old."""
    data = getattr(hass, "data", None)
    if isinstance(data, dict):
        data.pop(_DATA_FINISHED, None)


def _version_is_current(version: str | None) -> bool:
    """Return whether the installed app has what the flow relies on."""
    from awesomeversion import (  # noqa: PLC0415
        AwesomeVersion,
        AwesomeVersionException,
    )

    if not version:
        return False
    try:
        return bool(AwesomeVersion(version) >= AwesomeVersion(LOGIN_APP_MIN_VERSION))
    except AwesomeVersionException:
        return False


class LoginAppRun:
    """One sign-in with the login app, from the store to the bundle."""

    def __init__(
        self,
        hass: HomeAssistant,
        *,
        remove_afterwards: bool,
        on_progress: Callable[[float], None] | None = None,
    ) -> None:
        """Remember what to do with the app once the sign-in is over."""
        self._hass = hass
        self._on_progress = on_progress
        self._remove_afterwards = remove_afterwards
        self._manager: AddonManager | None = None
        self._options_before: dict[str, Any] | None = None
        self._repository_added = False
        self._started_at = 0.0
        self._closed = False
        # A step that waits for the user is cancelled, any other one is awaited.
        self.waiting_for_user = False
        self.slug: str | None = None
        self.bundle: tuple[Path, _SecretsScanResult] | None = None

    async def async_install(self) -> None:
        """Make sure a current version of the app is installed."""
        # From here on the app belongs to this run. An earlier one, for example of
        # a setup window that is still open, gives up and leaves the app alone.
        before = self._hass.data.get(_DATA_OWNER)
        self._hass.data[_DATA_OWNER] = self
        async with self._lock:
            if before is not None:
                self._repository_added = before._repository_added
                self._options_before = before._options_before
            await self._async_install_current()

    @property
    def _lock(self) -> asyncio.Lock:
        lock: asyncio.Lock = self._hass.data.setdefault(_DATA_LOCK, asyncio.Lock())
        return lock

    @property
    def _replaced(self) -> bool:
        """Return whether a newer run has taken the app over."""
        return self._hass.data.get(_DATA_OWNER) is not self

    async def _async_install_current(self) -> None:
        from homeassistant.components.hassio import (  # noqa: PLC0415
            AddonError,
            AddonManager,
            AddonState,
        )

        self.slug = await self._async_find_app()
        self._manager = AddonManager(self._hass, _LOGGER, LOGIN_APP_NAME, self.slug)
        try:
            info = await self._manager.async_get_addon_info()
            if info.state is AddonState.NOT_INSTALLED:
                with self._watch_download("install"):
                    await self._manager.async_schedule_install_addon()
            elif info.update_available and not _version_is_current(info.version):
                with self._watch_download("update"):
                    await self._manager.async_update_addon()
            info = await self._manager.async_get_addon_info()
        except AddonError as err:
            raise LoginAppError("login_app_install_failed", str(err)) from err
        if not _version_is_current(info.version):
            raise LoginAppError(
                "login_app_outdated",
                f"{self.slug} {info.version} is older than {LOGIN_APP_MIN_VERSION}",
            )

    @contextlib.contextmanager
    def _watch_download(self, action: str) -> Iterator[None]:
        """Pass the Supervisor's download progress on while the block runs.

        Only for show: without it, for example on a Home Assistant that has no
        such job list, the install runs all the same.
        """
        unsubscribe: list[Callable[[], None]] = []

        @callback  # type: ignore[untyped-decorator]
        def _changed(job: Any) -> None:
            if self._on_progress is not None and not job.done:
                self._on_progress(min(max(job.progress / 100, 0.0), 1.0))

        try:
            from homeassistant.components.hassio.const import (  # noqa: PLC0415
                JOBS_COORDINATOR,
            )
            from homeassistant.components.hassio.coordinator import (  # noqa: PLC0415
                JobSubscription,
            )

            jobs = self._hass.data[JOBS_COORDINATOR]
            # The Supervisor renamed its jobs together with add-ons to apps.
            unsubscribe.extend(
                jobs.subscribe(
                    JobSubscription(
                        _changed, name=f"{prefix}_manager_{action}", reference=self.slug
                    )
                )
                for prefix in ("addon", "app")
            )
        except (ImportError, KeyError) as err:
            _LOGGER.debug("No download progress: %s", type(err).__name__)
        try:
            yield
        finally:
            # Some cores return nothing when a matching job already ran.
            for stop in filter(None, unsubscribe):
                stop()

    async def _async_find_app(self) -> str:
        """Return the app's slug; add its repository when no store has it."""
        from aiohasupervisor import SupervisorError  # noqa: PLC0415
        from aiohasupervisor.models import StoreAddRepository  # noqa: PLC0415
        from homeassistant.components.hassio import (  # noqa: PLC0415
            get_supervisor_client,
        )

        store = get_supervisor_client(self._hass).store

        async def _find() -> str | None:
            apps = [
                app
                for app in await store.addons_list()
                if app.slug.endswith(f"_{LOGIN_APP_SLUG}")
            ]
            # An installed copy wins: never put a second one next to it.
            apps.sort(key=lambda app: not app.installed)
            return apps[0].slug if apps else None

        try:
            if (slug := await _find()) is not None:
                return slug
            await store.add_repository(
                StoreAddRepository(repository=LOGIN_APP_REPOSITORY)
            )
            self._repository_added = True
            if (slug := await _find()) is not None:
                return slug
        except SupervisorError as err:
            raise LoginAppError("login_app_install_failed", str(err)) from err
        raise LoginAppError(
            "login_app_install_failed",
            f"{LOGIN_APP_REPOSITORY} has no {LOGIN_APP_SLUG}",
        )

    async def async_start(self) -> None:
        """Start the app for a fresh sign-in, for any account."""
        from homeassistant.components.hassio import (  # noqa: PLC0415
            AddonError,
            AddonState,
        )

        manager = self._manager
        assert manager is not None
        # Under the lock and only as the owner: the start of a setup window left
        # open before would otherwise restart the app under a newer sign-in.
        async with self._lock:
            if self._replaced:
                raise LoginAppError("login_app_incomplete", "a newer sign-in started")
            try:
                info = await manager.async_get_addon_info()
                if info.state is AddonState.RUNNING:
                    await manager.async_stop_addon()
                if self._options_before is None:
                    self._options_before = dict(info.options)
                options = {
                    key: value
                    for key, value in self._options_before.items()
                    if key != "google_email"
                }
                # A bundle of an earlier run would otherwise end this one at once.
                options["reauth"] = True
                await manager.async_set_addon_options(options)
                self._started_at = time.time()
                await manager.async_start_addon()
            except AddonError as err:
                raise LoginAppError("login_app_start_failed", str(err)) from err

    async def async_wait_for_bundle(self) -> None:
        """Wait until the app has stopped, then take the bundle it wrote.

        A bundle is only read once the run is over. It must be newer than the
        start and carry the shared key. ``/share`` is open to other apps, network
        shares and backups, so the file does not stay there: from here on the
        sign-in is in memory, also for a setup that is started anew.
        """
        from homeassistant.components.hassio import (  # noqa: PLC0415
            AddonError,
            AddonState,
        )

        manager = self._manager
        assert manager is not None
        self.waiting_for_user = True
        begun = time.monotonic()
        was_running = False
        stopped_reads = 0
        while stopped_reads < _STOPPED_READS:
            await asyncio.sleep(_POLL_SECONDS)
            if self._replaced:
                raise LoginAppError("login_app_incomplete", "a newer sign-in started")
            waited = time.monotonic() - begun
            if waited > _LOGIN_TIMEOUT_SECONDS:
                raise LoginAppError("login_app_incomplete", "the sign-in timed out")
            try:
                info = await manager.async_get_addon_info()
            except AddonError as err:
                _LOGGER.debug("Login app state not readable, trying again: %s", err)
                continue
            if info.state is AddonState.RUNNING:
                was_running = True
                stopped_reads = 0
            elif was_running or waited > _START_GRACE_SECONDS:
                stopped_reads += 1

        self.bundle = await self._hass.async_add_executor_job(self._take_bundle)
        if self.bundle is None:
            raise LoginAppError(
                "login_app_incomplete", "the app stopped without a complete sign-in"
            )
        self._hass.data[_DATA_FINISHED] = (self.bundle, time.monotonic())
        asyncio.get_running_loop().call_later(
            _FINISHED_SECONDS + 1, finished_sign_in, self._hass
        )

    def _take_bundle(self) -> tuple[Path, _SecretsScanResult] | None:
        """Read the bundle of this run and delete the file. Blocking."""
        # discovery imports config_flow, which imports this module.
        from .discovery import (  # noqa: PLC0415
            _default_addon_share_path,
            read_secrets_bundle,
        )

        path = _default_addon_share_path()
        scan = read_secrets_bundle(path)
        # One second of slack for file systems with coarse times.
        if scan is None or scan.mtime < self._started_at - 1:
            return None
        shared_key = scan.bundle.get("shared_key")
        if not isinstance(shared_key, str) or not shared_key.strip():
            return None
        try:
            path.unlink()
        except OSError as err:
            _LOGGER.warning("Delete %s by hand: %s", path, type(err).__name__)
        return path, scan

    async def async_close(self) -> None:
        """Stop the app and put it back, or remove it. Never raises."""
        if self._closed:
            return
        self._closed = True
        async with self._lock:
            if self._replaced:
                return
            await self._async_put_back()
            self._hass.data.pop(_DATA_OWNER, None)

    async def _async_put_back(self) -> None:
        from aiohasupervisor import SupervisorError  # noqa: PLC0415
        from homeassistant.components.hassio import (  # noqa: PLC0415
            AddonError,
            AddonState,
            get_supervisor_client,
        )

        manager = self._manager
        if manager is None:
            return
        try:
            info = await manager.async_get_addon_info()
            if info.state is AddonState.RUNNING:
                await manager.async_stop_addon()
            if info.state is AddonState.NOT_INSTALLED:
                return
            if not self._remove_afterwards:
                if self._options_before is not None:
                    await manager.async_set_addon_options(self._options_before)
                return
            await manager.async_uninstall_addon()
            if self._repository_added and self.slug is not None:
                await get_supervisor_client(self._hass).store.remove_repository(
                    self.slug.removesuffix(f"_{LOGIN_APP_SLUG}")
                )
        except (AddonError, SupervisorError) as err:
            _LOGGER.warning("Could not tidy up the login app: %s", err)


class LoginAppFlowMixin:
    """The config flow steps around :class:`LoginAppRun`.

    ``login_app`` explains and asks, ``login_app_install`` and ``login_app_start``
    show progress, ``login_app_sign_in`` opens the app's page in the browser, and
    ``login_app_finish`` hands the bundle to the existing import. A failed step
    returns to ``login_app`` with the reason, so the user can simply try again.
    """

    hass: HomeAssistant
    flow_id: str

    _login_run: LoginAppRun | None = None
    _login_task: asyncio.Task[None] | None = None
    _login_error: str | None = None
    _login_base_url: str | None = None
    _login_low_memory_accepted: bool = False
    _login_remove_app: bool = True

    async def async_step_login_app(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Explain what happens, and start once the user agrees."""
        flow: Any = self
        errors: dict[str, str] = {}
        available = await self.hass.async_add_executor_job(available_memory_mib)
        if self._login_error is not None:
            errors["base"], self._login_error = self._login_error, None
        elif user_input is not None:
            self._login_remove_app = bool(user_input.get(FIELD_REMOVE_APP, True))
            # Only a request knows the address the browser uses; keep it for the
            # sign-in step, which a background task reaches.
            self._login_base_url = frontend_base_url(self.hass)
            if self._login_base_url is None:
                errors["base"] = "login_app_no_url"
            elif (
                available is not None
                and available < MIN_AVAILABLE_MEMORY_MIB
                and not self._login_low_memory_accepted
            ):
                # Submitting the same form again is the confirmation.
                self._login_low_memory_accepted = True
                errors["base"] = "login_app_low_memory"
            else:
                self._login_run = LoginAppRun(
                    self.hass,
                    remove_afterwards=self._login_remove_app,
                    on_progress=getattr(flow, "async_update_progress", None),
                )
                return await self.async_step_login_app_install()

        result: FlowResult = flow.async_show_form(
            step_id="login_app",
            data_schema=vol.Schema(
                {vol.Required(FIELD_REMOVE_APP, default=self._login_remove_app): bool}
            ),
            errors=errors,
            description_placeholders={
                "app": LOGIN_APP_NAME,
                "available_memory": "?" if available is None else str(available),
                "needed_memory": str(MIN_AVAILABLE_MEMORY_MIB),
            },
        )
        return result

    async def async_step_login_app_install(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Install the app, which is a download of about 270 MB."""
        assert self._login_run is not None
        return self._login_app_progress(
            "login_app_install", self._login_run.async_install, "login_app_start"
        )

    async def async_step_login_app_start(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Start the app."""
        assert self._login_run is not None
        return self._login_app_progress(
            "login_app_start", self._login_run.async_start, "login_app_sign_in"
        )

    def _login_app_progress(
        self,
        step_id: str,
        job: Callable[[], Coroutine[Any, Any, None]],
        next_step_id: str,
    ) -> FlowResult:
        """Show progress while ``job`` runs, then go on or back with its error."""
        flow: Any = self
        if self._login_task is None:
            self._login_task = self.hass.async_create_task(
                job(), f"googlefindmy {step_id}"
            )
        if not self._login_task.done():
            result: FlowResult = flow.async_show_progress(
                step_id=step_id,
                progress_action=step_id,
                progress_task=self._login_task,
                description_placeholders={"app": LOGIN_APP_NAME},
            )
            return result
        task, self._login_task = self._login_task, None
        if (reason := self._login_app_failure(task)) is not None:
            self._login_app_fail(reason)
            next_step_id = "login_app"
        done: FlowResult = flow.async_show_progress_done(next_step_id=next_step_id)
        return done

    async def async_step_login_app_sign_in(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Send the user to the app's page until the sign-in is over."""
        flow: Any = self
        run = self._login_run
        assert run is not None and run.slug is not None
        if self._login_task is None:
            self._login_task = self.hass.async_create_background_task(
                self._async_login_app_watch(run), "googlefindmy login_app_sign_in"
            )
        elif run.bundle is not None or self._login_error is not None:
            self._login_task = None
            done: FlowResult = flow.async_external_step_done(
                next_step_id="login_app_finish"
            )
            return done
        url = f"{self._login_base_url}{app_page_path(self.hass, run.slug)}"
        result: FlowResult = flow.async_external_step(
            step_id="login_app_sign_in",
            url=url,
            description_placeholders={"url": url},
        )
        return result

    async def _async_login_app_watch(self, run: LoginAppRun) -> None:
        """Wait for the sign-in, then move the flow on from outside a request."""
        try:
            await run.async_wait_for_bundle()
        except LoginAppError as err:
            _LOGGER.warning("Sign in with Google: %s", err)
            self._login_error = err.reason
        except Exception:
            _LOGGER.exception("Sign in with Google: unexpected error")
            self._login_error = "unknown"
        try:
            await self.hass.config_entries.flow.async_configure(
                flow_id=self.flow_id, user_input={}
            )
        except data_entry_flow.UnknownFlow:
            _LOGGER.debug("The flow was closed before the sign-in was over")

    async def async_step_login_app_finish(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Import the bundle, or return to the start with the reason."""
        flow: Any = self
        run = self._login_run
        bundle = run.bundle if run is not None else None
        self._login_app_tidy_up()
        if bundle is None:
            return await self.async_step_login_app()
        flow._local_bundle_candidate = bundle
        return await self.async_step_login_app_resume({FIELD_USE_SIGN_IN: True})

    async def async_step_login_app_resume(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Import a finished sign-in, or offer one whose setup was not finished."""
        flow: Any = self
        scan = flow._local_bundle_candidate[1]
        errors: dict[str, str] = {}
        result: FlowResult | None
        if user_input is not None:
            if not user_input.get(FIELD_USE_SIGN_IN, False):
                flow._local_bundle_candidate = None
                forget_finished_sign_in(self.hass)
                result = await flow.async_step_user()
                return result
            result = await flow._async_import_local_bundle(scan, errors)
            if result is not None:
                return result
        result = flow.async_show_form(
            step_id="login_app_resume",
            data_schema=vol.Schema(
                {vol.Required(FIELD_USE_SIGN_IN, default=True): bool}
            ),
            errors=errors,
            description_placeholders={"email": scan.email},
        )
        return result

    def _login_app_failure(self, task: asyncio.Task[None]) -> str | None:
        """Return the error key of a finished step, ``None`` when it worked."""
        if task.cancelled():
            return "unknown"
        if (err := task.exception()) is None:
            return None
        if isinstance(err, LoginAppError):
            _LOGGER.warning("Sign in with Google: %s", err)
            return err.reason
        _LOGGER.error("Sign in with Google: unexpected error", exc_info=err)
        return "unknown"

    def _login_app_fail(self, reason: str) -> None:
        """Keep the reason for the form and put the app back."""
        self._login_error = reason
        self._login_app_tidy_up()

    def _login_app_tidy_up(self) -> None:
        """End this flow's use of the app, also when the dialog was closed.

        A running install or start is awaited first, so a closed dialog cannot
        leave behind an app that nobody asked to keep. Runs on its own: neither
        the import nor the user has to wait for it.
        """
        run, self._login_run = self._login_run, None
        task, self._login_task = self._login_task, None
        if run is None:
            return

        async def _close() -> None:
            if task is not None and not task.done():
                if run.waiting_for_user:
                    task.cancel()
                await asyncio.wait({task})
            await run.async_close()

        self.hass.async_create_task(_close(), "googlefindmy login_app tidy up")
