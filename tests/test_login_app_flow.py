# tests/test_login_app_flow.py
""" "Sign in with Google": the config flow installs, runs and tidies up the login app.

A fake Supervisor stands in for ``homeassistant.components.hassio`` and
``aiohasupervisor``; it keeps the order of the calls, because the order is the
contract: options before the start, the bundle read only after the stop, the app
put back (or removed) whatever happened.
"""

from __future__ import annotations

import asyncio
import enum
import json
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

from custom_components.googlefindmy import discovery, login_app

SLUG = "f1f8fe01_googlefindmy_login"
BUNDLE = {"username": "user@example.com", "aas_token": "aas_et/x", "shared_key": "ab"}


class _AddonState(enum.Enum):
    NOT_INSTALLED = "not_installed"
    NOT_RUNNING = "not_running"
    RUNNING = "running"


class _AddonError(Exception):
    pass


class _SupervisorError(Exception):
    pass


class FakeSupervisor:
    """One app store with the login app in a repository that can be missing."""

    def __init__(self, share: Path) -> None:
        self.share = share
        self.in_store = False
        self.installed = False
        self.running = False
        self.version = login_app.LOGIN_APP_MIN_VERSION
        self.update_available = False
        self.options: dict[str, Any] = {"reauth": False, "debug": False}
        self.bundle: dict[str, Any] | None = dict(BUNDLE)
        self.reads_until_stop = 3
        self.fail_on: str | None = None
        self.calls: list[str] = []

    def _call(self, name: str) -> None:
        self.calls.append(name)
        if self.fail_on == name:
            raise _AddonError(name)

    # --- store client ---
    async def addons_list(self) -> list[SimpleNamespace]:
        found = [SimpleNamespace(slug=SLUG, installed=self.installed)]
        other = SimpleNamespace(slug="core_ssh", installed=True)
        return [other, *(found if self.in_store else [])]

    async def add_repository(self, options: SimpleNamespace) -> None:
        self.calls.append(f"add {options.repository}")
        self.in_store = True

    async def remove_repository(self, repository: str) -> None:
        self.calls.append(f"remove {repository}")

    # --- add-on manager ---
    async def async_get_addon_info(self) -> SimpleNamespace:
        if self.running:
            self.reads_until_stop -= 1
            if self.reads_until_stop < 0:
                self.running = False
                if self.bundle is not None:
                    self.share.write_text(json.dumps(self.bundle), encoding="utf-8")
        state = _AddonState.NOT_INSTALLED
        if self.installed:
            state = _AddonState.RUNNING if self.running else _AddonState.NOT_RUNNING
        return SimpleNamespace(
            state=state,
            version=self.version if self.installed else None,
            update_available=self.update_available,
            options=dict(self.options),
        )

    async def async_schedule_install_addon(self) -> None:
        self._call("install")
        self.installed = True

    async def async_update_addon(self) -> None:
        self._call("update")
        self.version = login_app.LOGIN_APP_MIN_VERSION

    async def async_set_addon_options(self, options: dict[str, Any]) -> None:
        self._call("options")
        self.options = dict(options)

    async def async_start_addon(self) -> None:
        self._call("start")
        self.running = True

    async def async_stop_addon(self) -> None:
        self._call("stop")
        self.running = False

    async def async_uninstall_addon(self) -> None:
        self._call("uninstall")
        self.installed = False


@pytest.fixture
def supervisor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeSupervisor:
    fake = FakeSupervisor(tmp_path / "secrets.json")

    hassio = ModuleType("homeassistant.components.hassio")
    hassio.AddonError = _AddonError  # type: ignore[attr-defined]
    hassio.AddonState = _AddonState  # type: ignore[attr-defined]
    hassio.AddonManager = lambda hass, logger, name, slug: fake  # type: ignore[attr-defined]
    hassio.get_supervisor_client = lambda hass: SimpleNamespace(store=fake)  # type: ignore[attr-defined]
    client = ModuleType("aiohasupervisor")
    client.SupervisorError = _SupervisorError  # type: ignore[attr-defined]
    models = ModuleType("aiohasupervisor.models")
    models.StoreAddRepository = SimpleNamespace  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "homeassistant.components.hassio", hassio)
    monkeypatch.setitem(sys.modules, "aiohasupervisor", client)
    monkeypatch.setitem(sys.modules, "aiohasupervisor.models", models)

    monkeypatch.setattr(login_app, "_POLL_SECONDS", 0)
    monkeypatch.setattr(discovery, "_default_addon_share_path", lambda: fake.share)
    return fake


@pytest.fixture
def hass(hass_executor_stub: Callable[..., SimpleNamespace]) -> SimpleNamespace:
    return hass_executor_stub(data={"frontend_panels": {"app": object()}})


def _run(hass: SimpleNamespace, *, remove: bool) -> login_app.LoginAppRun:
    return login_app.LoginAppRun(hass, remove_afterwards=remove)  # type: ignore[arg-type]


async def _sign_in(run: login_app.LoginAppRun) -> None:
    await run.async_install()
    await run.async_start()
    await run.async_wait_for_bundle()


# --- LoginAppRun ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_first_sign_in_installs_and_leaves_nothing_behind(
    hass: SimpleNamespace, supervisor: FakeSupervisor
) -> None:
    run = _run(hass, remove=True)
    await _sign_in(run)
    assert run.slug == SLUG
    assert run.bundle is not None
    assert run.bundle[0] == supervisor.share
    assert run.bundle[1].email == BUNDLE["username"]

    await run.async_close()
    await run.async_close()  # A second close does nothing.
    assert supervisor.calls == [
        f"add {login_app.LOGIN_APP_REPOSITORY}",
        "install",
        "options",
        "start",
        "uninstall",
        "remove f1f8fe01",
    ]


@pytest.mark.asyncio
async def test_kept_app_gets_its_own_options_back(
    hass: SimpleNamespace, supervisor: FakeSupervisor
) -> None:
    supervisor.in_store = supervisor.installed = True
    before = {"reauth": False, "debug": True, "google_email": "other@example.com"}
    supervisor.options = dict(before)
    run = _run(hass, remove=False)
    await run.async_install()
    await run.async_start()
    # A fresh sign-in for any account, with the user's other options kept.
    assert supervisor.options == {"reauth": True, "debug": True}

    await run.async_wait_for_bundle()
    await run.async_close()
    assert supervisor.options == before
    assert supervisor.calls == ["options", "start", "options"]


@pytest.mark.asyncio
async def test_running_app_is_restarted_for_this_sign_in(
    hass: SimpleNamespace, supervisor: FakeSupervisor
) -> None:
    supervisor.in_store = supervisor.installed = supervisor.running = True
    supervisor.reads_until_stop = 99
    run = _run(hass, remove=False)
    await run.async_install()
    await run.async_start()
    assert supervisor.calls == ["stop", "options", "start"]


@pytest.mark.parametrize("returns_stop", [True, False])
@pytest.mark.asyncio
async def test_download_progress_is_passed_on(
    hass: SimpleNamespace,
    supervisor: FakeSupervisor,
    monkeypatch: pytest.MonkeyPatch,
    returns_stop: bool,
) -> None:
    """Also on a core whose subscription returns nothing to call at the end."""
    subscribed: dict[str, Any] = {}
    shown: list[float] = []

    def _subscribe(subscription: SimpleNamespace) -> Callable[[], None] | None:
        subscribed[subscription.name] = subscription
        if not returns_stop:
            return None
        return lambda: subscribed.pop(subscription.name)  # type: ignore[no-any-return]

    const = ModuleType("homeassistant.components.hassio.const")
    const.JOBS_COORDINATOR = "jobs"  # type: ignore[attr-defined]
    coordinator = ModuleType("homeassistant.components.hassio.coordinator")
    coordinator.JobSubscription = lambda callback, **names: SimpleNamespace(  # type: ignore[attr-defined]
        callback=callback, **names
    )
    monkeypatch.setitem(sys.modules, const.__name__, const)
    monkeypatch.setitem(sys.modules, coordinator.__name__, coordinator)
    hass.data["jobs"] = SimpleNamespace(subscribe=_subscribe)
    install = supervisor.async_schedule_install_addon

    async def _install() -> None:
        job = subscribed["addon_manager_install"]
        assert job.reference == SLUG
        for progress, done in ((40, False), (140, False), (100, True)):
            job.callback(SimpleNamespace(progress=progress, done=done))
        await install()

    monkeypatch.setattr(supervisor, "async_schedule_install_addon", _install)
    run = login_app.LoginAppRun(
        hass,  # type: ignore[arg-type]
        remove_afterwards=True,
        on_progress=shown.append,
    )
    await run.async_install()
    assert shown == [0.4, 1.0]
    assert bool(subscribed) is not returns_stop


@pytest.mark.asyncio
async def test_old_app_is_updated_or_refused(
    hass: SimpleNamespace, supervisor: FakeSupervisor
) -> None:
    supervisor.in_store = supervisor.installed = True
    supervisor.version = "0.1.3"
    with pytest.raises(login_app.LoginAppError) as refused:
        await _run(hass, remove=False).async_install()
    assert refused.value.reason == "login_app_outdated"

    supervisor.update_available = True
    await _run(hass, remove=False).async_install()
    assert supervisor.calls == ["update"]


@pytest.mark.parametrize(
    "bundle",
    [None, {"username": "user@example.com", "aas_token": "aas_et/x"}],
    ids=["no file", "no shared key"],
)
@pytest.mark.asyncio
async def test_incomplete_sign_in_is_not_imported(
    hass: SimpleNamespace, supervisor: FakeSupervisor, bundle: dict[str, Any] | None
) -> None:
    supervisor.bundle = bundle
    with pytest.raises(login_app.LoginAppError) as failed:
        await _sign_in(_run(hass, remove=True))
    assert failed.value.reason == "login_app_incomplete"


@pytest.mark.asyncio
async def test_bundle_of_an_earlier_run_is_not_imported(
    hass: SimpleNamespace, supervisor: FakeSupervisor
) -> None:
    import os

    supervisor.share.write_text(json.dumps(BUNDLE), encoding="utf-8")
    os.utime(supervisor.share, (1_700_000_000, 1_700_000_000))
    supervisor.bundle = None
    with pytest.raises(login_app.LoginAppError) as failed:
        await _sign_in(_run(hass, remove=True))
    assert failed.value.reason == "login_app_incomplete"


@pytest.mark.parametrize(
    ("step", "reason"),
    [("install", "login_app_install_failed"), ("start", "login_app_start_failed")],
)
@pytest.mark.asyncio
async def test_supervisor_failures_have_their_own_reason(
    hass: SimpleNamespace, supervisor: FakeSupervisor, step: str, reason: str
) -> None:
    supervisor.fail_on = step
    with pytest.raises(login_app.LoginAppError) as failed:
        await _sign_in(_run(hass, remove=True))
    assert failed.value.reason == reason


@pytest.mark.asyncio
async def test_close_stops_a_running_app_and_never_raises(
    hass: SimpleNamespace, supervisor: FakeSupervisor
) -> None:
    supervisor.reads_until_stop = 99
    run = _run(hass, remove=True)
    await run.async_install()
    await run.async_start()
    supervisor.fail_on = "uninstall"
    await run.async_close()
    assert supervisor.calls[-2:] == ["stop", "uninstall"]


# --- helpers --------------------------------------------------------------------


def test_available_memory_reads_the_host_value(tmp_path: Path) -> None:
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal: 4000000 kB\nMemAvailable: 1048576 kB\n", "ascii")
    assert login_app.available_memory_mib(meminfo) == 1024
    assert login_app.available_memory_mib(tmp_path / "missing") is None


def test_app_page_path_follows_the_frontend() -> None:
    new = SimpleNamespace(data={"frontend_panels": {"app": object()}})
    old = SimpleNamespace(data={"frontend_panels": {}})
    assert login_app.app_page_path(new, SLUG) == f"/app/{SLUG}"  # type: ignore[arg-type]
    assert login_app.app_page_path(old, SLUG) == f"/hassio/ingress/{SLUG}"  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("components", "expected"), [({"hassio"}, True), (set(), False), (None, False)]
)
def test_only_supervised_installations_offer_it(
    components: set[str] | None, expected: bool
) -> None:
    hass = SimpleNamespace(config=SimpleNamespace(components=components))
    assert login_app.login_app_supported(hass) is expected  # type: ignore[arg-type]
    assert login_app.login_app_supported(None) is False


# --- flow steps -----------------------------------------------------------------


class _Flow(login_app.LoginAppFlowMixin):
    """The mixin with the flow results reduced to plain dictionaries."""

    flow_id = "flow"

    def __init__(self, hass: SimpleNamespace) -> None:
        self.hass = hass  # type: ignore[assignment]
        self._local_bundle_candidate: Any = None
        self.imported: dict[str, Any] | None = None

    def __getattr__(self, name: str) -> Any:
        if not name.startswith("async_"):
            raise AttributeError(name)
        return lambda **kwargs: {"result": name, **kwargs}

    async def _async_import_local_bundle(
        self, scan: Any, errors: dict[str, str]
    ) -> dict[str, Any]:
        self.imported = scan.bundle
        return {"result": "imported"}

    async def async_step_user(self) -> dict[str, Any]:
        return {"result": "user"}


@pytest.fixture
def flow(
    hass: SimpleNamespace,
    supervisor: FakeSupervisor,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[_Flow]:
    def _task(job: Any, name: str) -> asyncio.Task[None]:
        return asyncio.get_running_loop().create_task(job, name=name)

    flow = _Flow(hass)

    async def _configure(*, flow_id: str, user_input: dict[str, Any]) -> None:
        assert flow_id == "flow"
        flow.moved_on = await flow.async_step_login_app_sign_in(user_input)  # type: ignore[attr-defined]

    hass.async_create_task = _task
    hass.async_create_background_task = _task
    hass.config_entries = SimpleNamespace(
        flow=SimpleNamespace(async_configure=_configure)
    )
    monkeypatch.setattr(login_app, "available_memory_mib", lambda: 4000)
    monkeypatch.setattr(login_app, "frontend_base_url", lambda hass: "https://ha.test")
    yield flow


async def _until_sign_in(flow: _Flow) -> dict[str, Any]:
    """Follow the progress steps as the frontend does."""
    step: Any = await flow.async_step_login_app({"remove_app": True})
    while step["result"] in ("async_show_progress", "async_show_progress_done"):
        if step["result"] == "async_show_progress":
            await asyncio.wait({step["progress_task"]})
            name = step["step_id"]
        else:
            name = step["next_step_id"]
        step = await getattr(flow, f"async_step_{name}")()
    assert isinstance(step, dict)
    return step


async def _wait_for_tidy_up(supervisor: FakeSupervisor, call: str) -> None:
    for _ in range(50):
        if call in supervisor.calls:
            return
        await asyncio.sleep(0)
    raise AssertionError(supervisor.calls)


@pytest.mark.asyncio
async def test_flow_opens_the_app_page_and_imports(
    flow: _Flow, supervisor: FakeSupervisor
) -> None:
    step = await _until_sign_in(flow)
    assert step["result"] == "async_external_step"
    assert step["url"] == f"https://ha.test/app/{SLUG}"

    # Nobody polls: the flow moves on by itself once the sign-in is over.
    await asyncio.wait_for(flow._login_task, 5)  # type: ignore[arg-type]
    assert flow.moved_on == {  # type: ignore[attr-defined]
        "result": "async_external_step_done",
        "next_step_id": "login_app_finish",
    }
    assert await flow.async_step_login_app_finish() == {"result": "imported"}
    assert flow._local_bundle_candidate[1].email == BUNDLE["username"]
    await _wait_for_tidy_up(supervisor, "uninstall")


@pytest.mark.asyncio
async def test_flow_returns_to_the_form_with_the_reason(
    flow: _Flow, supervisor: FakeSupervisor
) -> None:
    supervisor.fail_on = "start"
    step = await _until_sign_in(flow)
    assert step["step_id"] == "login_app"
    assert step["errors"] == {"base": "login_app_start_failed"}
    await _wait_for_tidy_up(supervisor, "uninstall")


@pytest.mark.asyncio
async def test_low_memory_needs_a_second_submit(
    flow: _Flow, supervisor: FakeSupervisor, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(login_app, "available_memory_mib", lambda: 500)
    step: Any = await flow.async_step_login_app({"remove_app": True})
    assert step["errors"] == {"base": "login_app_low_memory"}
    assert step["description_placeholders"]["available_memory"] == "500"
    assert supervisor.calls == []

    step = await flow.async_step_login_app({"remove_app": True})
    assert step["result"] == "async_show_progress"
    await step["progress_task"]


@pytest.mark.asyncio
async def test_closed_dialog_stops_and_removes_the_app(
    flow: _Flow, supervisor: FakeSupervisor
) -> None:
    supervisor.reads_until_stop = 10**9
    await _until_sign_in(flow)
    watch = flow._login_task
    flow._login_app_tidy_up()
    await _wait_for_tidy_up(supervisor, "uninstall")
    assert watch is not None and watch.cancelled()
    assert "stop" in supervisor.calls


@pytest.mark.asyncio
async def test_sign_in_survives_a_closed_tab_but_not_on_disk(
    flow: _Flow, supervisor: FakeSupervisor, hass: SimpleNamespace
) -> None:
    """The file is gone at once; the next setup can still use the sign-in."""
    await _until_sign_in(flow)
    await asyncio.wait_for(flow._login_task, 5)  # type: ignore[arg-type]
    assert not supervisor.share.exists()

    again = _Flow(hass)
    again._local_bundle_candidate = login_app.finished_sign_in(hass)  # type: ignore[arg-type]
    offer: Any = await again.async_step_login_app_resume()
    assert offer["step_id"] == "login_app_resume"
    assert offer["description_placeholders"] == {"email": BUNDLE["username"]}
    assert await again.async_step_login_app_resume({"use_sign_in": True}) == {
        "result": "imported"
    }
    assert again.imported is not None and again.imported["aas_token"]

    assert await again.async_step_login_app_resume({"use_sign_in": False}) == {
        "result": "user"
    }
    assert login_app.finished_sign_in(hass) is None  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_unfinished_sign_in_is_forgotten_after_a_while(
    hass: SimpleNamespace, supervisor: FakeSupervisor, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _sign_in(_run(hass, remove=True))
    assert login_app.finished_sign_in(hass) is not None  # type: ignore[arg-type]
    monkeypatch.setattr(login_app, "_FINISHED_SECONDS", -1)
    assert login_app.finished_sign_in(hass) is None  # type: ignore[arg-type]
    assert "googlefindmy_login_finished" not in hass.data


@pytest.mark.asyncio
async def test_a_window_left_open_cannot_restart_the_app(
    hass: SimpleNamespace, supervisor: FakeSupervisor
) -> None:
    """A start that comes late leaves the app of the newer sign-in alone."""
    supervisor.reads_until_stop = 10**9
    old, new = _run(hass, remove=True), _run(hass, remove=True)
    await old.async_install()
    await new.async_install()
    await new.async_start()
    calls = list(supervisor.calls)

    with pytest.raises(login_app.LoginAppError) as refused:
        await old.async_start()
    assert refused.value.reason == "login_app_incomplete"
    assert supervisor.calls == calls
    assert supervisor.running


@pytest.mark.asyncio
async def test_a_new_setup_takes_the_app_over(
    hass: SimpleNamespace, supervisor: FakeSupervisor
) -> None:
    """The window left open before must not remove the app of the new one."""
    supervisor.reads_until_stop = 10**9
    old, new = _run(hass, remove=True), _run(hass, remove=True)
    await old.async_install()
    await old.async_start()
    waiting = asyncio.ensure_future(old.async_wait_for_bundle())
    await asyncio.sleep(0)

    await new.async_install()
    with pytest.raises(login_app.LoginAppError):
        await asyncio.wait_for(waiting, 5)
    await old.async_close()
    assert "uninstall" not in supervisor.calls

    supervisor.reads_until_stop = 3
    await new.async_start()
    await new.async_wait_for_bundle()
    await new.async_close()
    assert supervisor.calls[-2] == "uninstall"
    assert supervisor.calls[-1].startswith("remove ")  # the old run had added it
