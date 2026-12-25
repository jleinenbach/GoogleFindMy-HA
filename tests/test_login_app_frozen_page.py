# tests/test_login_app_frozen_page.py
"""The sign-in app while Google's page hangs, or the user's page is cut off.

The app used to wait for Google's page before it read the user's page again, and
lost the connection to it. A picture that is late is no page that hangs. The tests
with a real page need Chromium or Chrome and are skipped without one.
"""

from __future__ import annotations

import asyncio
import gc
import json
import logging
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock
from urllib.parse import quote

import pytest

from tests.test_login_app_browser import CHROME, PATIENCE_S, _free_port, needs_chrome
from tests.test_login_app_guarantees import _client, _hears
from tests.test_login_app_review_1571 import PICTURE, _comes_true, _users, web
from tests.test_login_app_stop import _load

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytest.importorskip("aiohttp.web")

ANN = "ann@example.com"
AT = [50, 60]


class _HangingPage:
    """Takes inputs like Google's page and hangs at those of one kind."""

    def __init__(self, login: Any, hangs_at: str) -> None:
        self.taken: list[dict[str, Any]] = []
        self.goes_on = asyncio.Event()
        self._hangs_at = hangs_at
        login.browser.act = self._act
        login.browser.fit = AsyncMock()

    async def _act(self, event: dict[str, Any]) -> None:
        self.taken.append(event)
        if self._hangs_at in event:
            await self.goes_on.wait()

    async def has_taken(self, count: int) -> bool:
        async def check() -> bool:
            return len(self.taken) >= count

        return await _comes_true(check)


@asynccontextmanager
async def _connected(login: Any) -> AsyncIterator[tuple[Any, Any]]:
    """Open the user's page in step 1; yield the server's client and the page."""
    login.opened.set()
    await login.report(step=1)
    async with _client(login) as client:
        page = await client.ws_connect("/ws")
        try:
            assert await _hears(page) == {"step": 1}
            yield client, page
        finally:
            await page.close()


def _login(monkeypatch: pytest.MonkeyPatch) -> Any:
    module = _load()
    monkeypatch.setattr(module, "SILENT_LIMIT_S", 0.05)
    return module.Login(allowed="127.0.0.1")


@pytest.mark.asyncio
async def test_the_app_hears_the_user_while_the_page_hangs(
    monkeypatch: pytest.MonkeyPatch, socket_enabled: None
) -> None:
    """What is meant for the app itself does not wait for Google's page."""
    login = _login(monkeypatch)
    google = _HangingPage(login, "tap")
    async with _connected(login) as (_, page):
        await page.send_json({"tap": AT})
        assert await google.has_taken(1)
        await page.send_json({"skip": True})  # not in this step
        await page.send_json({"address": "ann"})
        told = [await _hears(page) for _ in range(2)]
        assert {"not_an_address": True} in told
        assert {"silent": True} in told
        assert not login.skipped.is_set()
        await page.send_json({"address": ANN})
        assert await asyncio.wait_for(login.address, PATIENCE_S) == ANN
        login.status = {"step": 3}
        await page.send_json({"skip": True})
        await asyncio.wait_for(login.skipped.wait(), PATIENCE_S)
        assert not google.goes_on.is_set()


@pytest.mark.asyncio
async def test_a_page_opened_meanwhile_hears_it_as_well(
    monkeypatch: pytest.MonkeyPatch, socket_enabled: None
) -> None:
    """And no page hears it once Google's goes on."""
    login = _login(monkeypatch)
    google = _HangingPage(login, "tap")
    async with _connected(login) as (client, page):
        await page.send_json({"tap": AT})
        assert await _hears(page) == {"silent": True}
        newer = await client.ws_connect("/ws")
        assert await _hears(newer) == {"step": 1, "silent": True}
        google.goes_on.set()
        assert await _hears(newer) == {"silent": False}
        newest = await client.ws_connect("/ws")
        assert await _hears(newest) == {"step": 1}
        await newer.close()
        await newest.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("first", "meanwhile", "taken"),
    [
        # A dropped tap takes along what is typed up to the next one.
        ({"tap": AT}, [{"tap": AT}, {"text": "a"}, {"key": "Enter"}], []),
        ({"text": "a"}, [{"text": "b"}, {"tap": AT}, {"text": "c"}], [{"text": "b"}]),
        # The field of what is only typed is still the one it was typed for.
        (
            {"text": "a"},
            [{"text": "b"}, {"key": "Enter"}],
            [{"text": "b"}, {"key": "Enter"}, {"text": "late"}],
        ),
        (
            {"tap": AT},
            [{"scroll": [*AT, 9]}, {"text": "a"}],
            [{"text": "a"}, {"text": "late"}],
        ),
        # A drag is dropped as a whole or not at all, and the button goes up.
        ({"tap": AT}, [{"press": AT}, {"move": AT}], []),
        ({"press": AT}, [{"press": AT}, {"move": AT}], [{"move": AT}, {"release": AT}]),
        (
            {"press": AT},
            [{"move": AT}, {"scroll": [*AT, 9]}, {"release": AT}, {"move": AT}],
            [{"move": AT}, {"release": AT}, {"text": "late"}],
        ),
    ],
)
async def test_inputs_for_a_picture_that_is_gone_are_dropped(
    monkeypatch: pytest.MonkeyPatch,
    socket_enabled: None,
    first: dict[str, Any],
    meanwhile: list[dict[str, Any]],
    taken: list[dict[str, Any]],
) -> None:
    """They would land on another page, or the text in another field."""
    login = _login(monkeypatch)
    google = _HangingPage(login, next(iter(first)))
    async with _connected(login) as (_, page):
        await page.send_json(first)
        assert await _hears(page) == {"silent": True}
        for event in [*meanwhile, {"size": [390, 600, 2]}, {"address": ANN}]:
            await page.send_json(event)
        await asyncio.wait_for(login.address, PATIENCE_S)  # so all of them have arrived
        google.goes_on.set()
        assert await _hears(page) == {"silent": False}
        # The rest of what was begun, and then something new.
        new = [{"scroll": [*AT, 1]}, {"tap": AT}, {"text": "new"}]
        for event in [{"release": AT}, {"text": "late"}, *new]:
            await page.send_json(event)
        assert await google.has_taken(len(taken) + 4)
        assert google.taken == [first, *taken, *new]
        login.browser.fit.assert_awaited_once_with(390, 600)  # a size is no input


@pytest.mark.asyncio
async def test_a_dropped_tap_counts_until_the_next_one(
    monkeypatch: pytest.MonkeyPatch, socket_enabled: None
) -> None:
    """Also when the page hangs a second time in between."""
    login = _login(monkeypatch)
    google = _HangingPage(login, "scroll")
    scroll = {"scroll": [*AT, 9]}
    async with _connected(login) as (_, page):
        for event in ({"tap": AT}, {"text": "a"}):
            await page.send_json(scroll)
            assert await _hears(page) == {"silent": True}
            await page.send_json(event)
            await page.send_json({"address": "ann"})
            assert await _hears(page) == {"not_an_address": True}
            google.goes_on.set()  # the event has arrived
            assert await _hears(page) == {"silent": False}
            google.goes_on.clear()
        for event in ({"text": "b"}, {"tap": AT}, {"text": "c"}):
            await page.send_json(event)
        assert await google.has_taken(4)
        assert google.taken == [scroll, scroll, {"tap": AT}, {"text": "c"}]


@pytest.mark.asyncio
async def test_a_slow_page_loses_nothing(
    monkeypatch: pytest.MonkeyPatch, socket_enabled: None
) -> None:
    """Inputs may have to wait: only a page that hangs has a picture that is gone."""
    module = _load()
    # Never reached: a slow computer must not make the page look like a hanging one.
    monkeypatch.setattr(module, "SILENT_LIMIT_S", 2 * PATIENCE_S)
    login = module.Login(allowed="127.0.0.1")
    google = _HangingPage(login, "scroll")
    inputs = [{"scroll": [*AT, 9]}, {"tap": AT}, {"text": "a"}, {"key": "Enter"}]
    async with _connected(login) as (_, page):
        for event in [*inputs, {"address": ANN}]:
            await page.send_json(event)
        await asyncio.wait_for(login.address, PATIENCE_S)  # so all of them have arrived
        google.goes_on.set()  # before the user is told
        assert await google.has_taken(len(inputs))
        assert google.taken == inputs


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("event", "sent"),
    [
        ({"text": "a"}, ["keyDown", "1"]),
        # Without the second half the button would stay down.
        ({"tap": AT}, ["mousePressed", "mouseReleased"]),
    ],
)
async def test_an_input_is_over_when_the_page_answers_again(
    event: dict[str, Any], sent: list[str]
) -> None:
    """One answer that takes too long is none yet; the page may still hang."""
    login = _load().Login()
    login.status = {"step": 1}
    login.browser.send = AsyncMock(side_effect=[TimeoutError(), {}])
    await login._hand_over(event)
    assert [
        call.kwargs.get("type") or call.kwargs["expression"]
        for call in login.browser.send.await_args_list
    ] == sent


@pytest.mark.asyncio
async def test_a_size_is_set_anew_after_a_hanging_page() -> None:
    """Given up halfway, it would leave the pictures stopped."""
    login = _load().Login()
    login.opened.set()
    login.status = {"step": 1}
    login.browser.fit = AsyncMock(side_effect=[TimeoutError(), None])
    await login._hand_over({"size": [390, 600, 2]})
    assert [call.args for call in login.browser.fit.await_args_list] == [
        (390, 600),
        (390, 600),
    ]


@pytest.mark.asyncio
async def test_an_unusable_input_does_not_stop_the_next(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    socket_enabled: None,
) -> None:
    """The log names the kind of the error only: its text could quote the input."""
    login = _login(monkeypatch)
    act = login.browser.act = AsyncMock(side_effect=[ValueError("secret"), None])
    with caplog.at_level(logging.INFO, logger="login"):
        async with _connected(login) as (_, page):
            await page.send_json({"text": "secret"})
            await page.send_json({"text": "b"})

            async def both() -> bool:
                return bool(act.await_count == 2)

            assert await _comes_true(both)
    assert [r.getMessage() for r in caplog.records if r.name == "login"] == [
        "An input was not passed on: ValueError"
    ]


@pytest.mark.asyncio
async def test_nothing_goes_on_after_the_browser_is_stopped(
    monkeypatch: pytest.MonkeyPatch, socket_enabled: None
) -> None:
    """Also while Google's page hangs."""
    login = _login(monkeypatch)
    google = _HangingPage(login, "tap")
    async with _connected(login) as (_, page):
        await page.send_json({"tap": AT})
        assert await google.has_taken(1)
        await login.browser.stop()
        assert login._passing_on.cancelled()
        assert not login.browser._tasks


@needs_chrome
@pytest.mark.asyncio
async def test_a_real_page_that_hangs(
    monkeypatch: pytest.MonkeyPatch, socket_enabled: None
) -> None:
    """A script keeps the page busy for longer than the connection may be silent."""
    module = _load()
    monkeypatch.setattr(module, "SILENT_LIMIT_S", 1)
    monkeypatch.setattr(module, "CHROMIUM", CHROME)
    # Pings as in the app, only faster: unread for 3 s, the connection is lost.
    response = module.web.WebSocketResponse
    monkeypatch.setattr(
        module.web, "WebSocketResponse", lambda heartbeat: response(heartbeat=2)
    )
    login = module.Login(allowed="127.0.0.1")
    login.browser = module.Browser(devtools_port=_free_port())
    html = (
        "<body style='margin:0;height:100vh'><script>window.taps=0;"
        "onmousedown=()=>{if(!taps++){const e=Date.now()+5000;while(Date.now()<e);}}"
        "</script>"
    )
    heard: asyncio.Queue[Any] = asyncio.Queue()

    async def read(page: Any) -> None:
        """Read all the time, as a browser does; that also answers the pings."""
        async for message in page:
            heard.put_nowait(message.json())

    async def hears(silent: bool) -> None:
        async with asyncio.timeout(PATIENCE_S):
            while (await heard.get()).get("silent") != silent:
                pass

    async def drawn() -> bool:
        """Before that, a tap can meet nothing."""
        script = "new Promise(done => requestAnimationFrame(() => done(window.taps)))"
        return bool(await login.browser.evaluate(script) == 0)

    async def tapped() -> bool:
        return bool(await login.browser.evaluate("taps") == 2)

    async with _client(login) as client:
        page = await client.ws_connect("/ws")
        reading = asyncio.ensure_future(read(page))
        try:
            await login.browser.start("en")
            await login.browser.open("data:text/html," + quote(html))
            assert await _comes_true(drawn)
            await login.report(step=1)
            await page.send_json({"tap": AT})
            await hears(True)
            await page.send_json({"tap": AT})
            await page.send_json({"address": ANN})
            # Sooner than the page goes on, which takes 5 s.
            assert await asyncio.wait_for(login.address, 3) == ANN
            await hears(False)
            assert await login.browser.evaluate("taps") == 1
            await page.send_json({"tap": AT})
            assert await _comes_true(tapped)
            assert not reading.done(), "the connection was lost"
        finally:
            await page.close()
            await asyncio.gather(reading, return_exceptions=True)


@needs_chrome
@pytest.mark.asyncio
async def test_the_user_reads_that_the_page_hangs(socket_enabled: None) -> None:
    """Next to whatever the page shows, and never after the end."""
    module = _load()
    login = module.Login(allowed="127.0.0.1")
    login.browser.fit = AsyncMock()
    await login.report(step=1)
    async with _users(module, login, 1) as (url, (user,)):
        await user.send("Page.navigate", url=url)
        await asyncio.wait_for(login.opened.wait(), PATIENCE_S)

        async def shows(script: str) -> bool:
            async def check() -> bool:
                return bool(await user.evaluate(script))

            return await _comes_true(check)

        text = "$('silent').textContent.includes('not responding')"
        height = "$('silent').offsetHeight"
        await login.browser.tell(image=PICTURE)
        assert await shows("!view.hidden && note.hidden")
        assert await user.evaluate(f"{height} === 0")
        before = await user.evaluate("main.clientHeight")
        await login.browser.tell(silent=True)
        assert await shows(f"{text} && {height} > 20")
        # Not cut off, and Google's page keeps its size.
        assert await user.evaluate("$('silent').scrollWidth <= innerWidth")
        assert await user.evaluate("main.clientHeight") == before
        # The question for the address stays, and so does the hint.
        await login.report(step=1, ask_address=True)
        assert await shows(f"!!note.querySelector('input') && {text}")
        await login.browser.tell(silent=False)
        assert await shows(f"!{text} && {height} === 0")
        # A lost connection takes it away; a new one brings it back if need be.
        await login.browser.tell(silent=True)
        assert await shows(text)
        await login.browser.viewer.close()
        assert await shows(f"!{text} && socket.readyState === 1")
        await login.browser.tell(silent=True)
        assert await shows(text)
        await login.browser.tell(done=True)
        await login.browser.tell(silent=True)
        await login.browser.tell(passkey=True)  # so all of them have arrived
        assert await shows("$('step').textContent.startsWith('No passkeys')")
        assert await user.evaluate(f"!{text}")


# --- The pictures, which are started apart from the inputs ---------------------------


@pytest.mark.asyncio
async def test_a_missing_picture_is_no_hanging_page(
    monkeypatch: pytest.MonkeyPatch, socket_enabled: None
) -> None:
    """Google's page has taken the size and takes the tap: neither has to wait."""
    module = _load()
    # Far enough apart for a slow machine.
    monkeypatch.setattr(module, "SILENT_LIMIT_S", 1.5)
    monkeypatch.setattr(module, "PICTURE_LIMIT_S", 2)
    monkeypatch.setattr(module, "PICTURE_TRIES", 2)
    login = module.Login(allowed="127.0.0.1")
    sent: list[str] = []

    async def send(method: str, **params: Any) -> dict[str, Any]:
        sent.append(params.get("type", method))
        return {}

    login.browser.send = send
    async with _connected(login) as (_, page):
        await page.send_json({"size": [390, 600, 2]})
        await page.send_json({"tap": AT})
        assert await _hears(page) == {"no_picture": True}
    assert sent.count("Page.startScreencast") == 2
    # Not only after the last try.
    assert sent.index("mouseReleased") < len(sent) - 1


@pytest.mark.asyncio
async def test_a_size_that_is_not_taken_is_a_hanging_page(
    monkeypatch: pytest.MonkeyPatch, socket_enabled: None
) -> None:
    """The size is the one part of it that Google's page has to answer."""
    login = _login(monkeypatch)
    goes_on = asyncio.Event()
    sent: list[str] = []

    async def send(method: str, **params: Any) -> dict[str, Any]:
        sent.append(params.get("type", method))
        if method == "Emulation.setDeviceMetricsOverride":
            await goes_on.wait()
        login.browser._pictured.set()
        return {}

    async def scrolled() -> bool:
        return "mouseWheel" in sent

    login.browser.send = send
    async with _connected(login) as (_, page):
        await page.send_json({"size": [390, 600, 2]})
        assert await _hears(page) == {"silent": True}
        await page.send_json({"tap": AT})
        await page.send_json({"address": ANN})
        await asyncio.wait_for(login.address, PATIENCE_S)  # so the tap has arrived
        goes_on.set()
        assert await _hears(page) == {"silent": False}
        await page.send_json({"scroll": [*AT, 1]})
        assert await _comes_true(scrolled)
    assert "mousePressed" not in sent


@pytest.mark.asyncio
async def test_a_new_size_replaces_the_start_before_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two that go on side by side would stop each other's pictures."""
    module = _load()
    monkeypatch.setattr(module, "PICTURE_LIMIT_S", 0.1)
    browser = module.Browser()
    widths: list[int] = []

    async def send(method: str, **params: Any) -> dict[str, Any]:
        if method == "Page.startScreencast":
            widths.append(params["maxWidth"])
            if widths.count(1000) == 2:
                browser._pictured.set()
        return {}

    browser.send = send
    async with asyncio.timeout(PATIENCE_S):
        await browser.fit(400, 600)
        while not widths:
            await asyncio.sleep(0)
        await browser.fit(500, 600)
        await browser.pictured()
    assert widths == [800, 1000, 1000]
    assert not browser._tasks


@pytest.mark.asyncio
async def test_a_start_without_an_answer_is_tried_again() -> None:
    """It counts as a start without a picture."""
    browser = _load().Browser()
    answers: list[Exception] = [TimeoutError()]

    async def send(method: str, **_params: Any) -> dict[str, Any]:
        if method == "Page.startScreencast":
            if answers:
                raise answers.pop()
            browser._pictured.set()
        return {}

    browser.send = send
    async with asyncio.timeout(PATIENCE_S):
        await browser.fit(400, 600)
        await browser.pictured()
    assert browser._pictured.is_set()


@pytest.mark.asyncio
async def test_a_late_picture_is_none_of_the_new_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Chromium still sends some after a stop, and the new start can have failed."""
    module = _load()
    monkeypatch.setattr(module, "PICTURE_LIMIT_S", 1)
    browser = module.Browser()
    browser._show = AsyncMock()
    comes_from = iter([1, 1, 3])  # the second start brings one of the first
    pictures: asyncio.Queue[int] = asyncio.Queue()

    async def messages() -> AsyncIterator[Any]:
        while True:
            params = {"sessionId": await pictures.get()}
            data = {"method": "Page.screencastFrame", "params": params}
            yield SimpleNamespace(data=json.dumps(data))

    async def send(method: str, **_params: Any) -> dict[str, Any]:
        if method == "Page.startScreencast":
            pictures.put_nowait(next(comes_from))
        return {}

    browser.send = send
    browser._socket = messages()
    reading = asyncio.ensure_future(browser._read())
    try:
        async with asyncio.timeout(PATIENCE_S):
            await browser.fit(400, 600)
            await browser.pictured()
            await browser.fit(500, 600)
            await browser.pictured()
    finally:
        reading.cancel()
        await asyncio.gather(reading, return_exceptions=True)
    assert next(comes_from, None) is None, "the late picture was taken for a new one"


@pytest.mark.asyncio
async def test_a_late_picture_does_not_hide_a_refused_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first start has brought none before the new size, so its number is new."""
    module = _load()
    monkeypatch.setattr(module, "PICTURE_LIMIT_S", 1)
    browser = module.Browser()
    browser._show = AsyncMock()
    widths: list[int] = []
    times: list[float] = []
    messages: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

    def picture(number: int) -> None:
        params = {"sessionId": number}
        messages.put_nowait({"method": "Page.screencastFrame", "params": params})

    class _Socket:
        async def send_json(self, command: dict[str, Any]) -> None:
            answer: dict[str, Any] = {"result": {}}
            if command["method"] == "Page.startScreencast":
                widths.append(command["params"]["maxWidth"])
                times.append(asyncio.get_running_loop().time())
                if len(widths) == 2:
                    answer = {"error": {"message": "Not attached to an active page"}}
            messages.put_nowait({"id": command["id"], **answer})
            if command["method"] == "Page.startScreencast" and len(widths) > 1:
                picture(len(widths) - 1)

        async def __aiter__(self) -> AsyncIterator[Any]:
            while True:
                yield SimpleNamespace(data=json.dumps(await messages.get()))

    browser._socket = _Socket()
    reading = asyncio.ensure_future(browser._read())
    try:
        async with asyncio.timeout(PATIENCE_S):
            await browser.fit(400, 600)
            while not widths:
                await asyncio.sleep(0)
            await browser.fit(500, 600)
            await browser.pictured()
    finally:
        reading.cancel()
        await asyncio.gather(reading, return_exceptions=True)
    assert widths == [800, 1000, 1000]
    # Else the tries could be used up before the page has changed.
    assert times[2] - times[1] > 0.9


@pytest.mark.asyncio
async def test_a_browser_lost_at_a_picture_leaves_no_error_behind(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Nobody waits for the task that shows it; the next command says it."""
    module = _load()
    browser = module.Browser()
    browser.send = AsyncMock(side_effect=module.LoginFailed("browser_closed"))
    browser._take_picture({"sessionId": 1, "data": PICTURE})
    async with asyncio.timeout(PATIENCE_S):
        while browser._tasks:
            await asyncio.sleep(0)
    browser.send.assert_awaited_once()
    gc.collect()  # a task whose error nobody has taken says so then
    assert "never retrieved" not in caplog.text


def _before_the_first_picture() -> tuple[Any, Any]:
    """A sign-in about to start the pictures, without a browser."""
    module = _load()
    login = module.Login()
    login.browser.start = AsyncMock()
    login._watch_fields = AsyncMock()
    login.opened.set()
    return module, login


@pytest.mark.asyncio
async def test_google_is_opened_after_the_first_picture() -> None:
    """A start that meets the change of page can fail. A new size starts anew."""
    _, login = _before_the_first_picture()
    browser = login.browser
    sent: list[str] = []

    async def send(method: str, **_params: Any) -> dict[str, Any]:
        sent.append(method)
        return {}

    async def started(count: int) -> None:
        while sent.count("Page.startScreencast") < count:
            await asyncio.sleep(0)

    browser.send = send
    signing_in = asyncio.ensure_future(login._sign_in())
    try:
        async with asyncio.timeout(PATIENCE_S):
            await started(1)
            await browser.fit(500, 600)
            await started(2)
            for _ in range(20):
                await asyncio.sleep(0)
            assert "Page.navigate" not in sent
            browser._pictured.set()
            while "Page.navigate" not in sent:
                await asyncio.sleep(0)
    finally:
        signing_in.cancel()
        await asyncio.gather(signing_in, return_exceptions=True)
        await browser.stop()


@pytest.mark.asyncio
async def test_a_browser_lost_at_the_first_picture_ends_the_sign_in() -> None:
    """The next command says so; nothing waits for a picture then."""
    module, login = _before_the_first_picture()
    lost = False

    async def send(method: str, **_params: Any) -> dict[str, Any]:
        nonlocal lost
        lost = lost or method == "Page.startScreencast"
        if lost:
            raise module.LoginFailed("browser_closed")
        return {}

    login.browser.send = send
    async with asyncio.timeout(PATIENCE_S):
        with pytest.raises(module.LoginFailed, match="^browser_closed$"):
            await login._sign_in()
    # Nobody waits for this one; an error of it would only be a noise in the log.
    assert login.browser._picturing.exception() is None
    await login.browser.stop()


# --- The connection of the user's page -----------------------------------------------

BAR = "$('silent').textContent"
RESTORED = f"{BAR}.includes('is being restored')"
MISSING = f"{BAR}.includes('may be missing')"


class _Interrupted:
    """The user's page behind a proxy, which opens connections without the app too."""

    def __init__(self, login: Any) -> None:
        self.login = login
        self.user: Any = None
        self._app_is_there = True
        self._held: Any = None  # a connection that stays open without the app
        self._viewer = login.viewer
        login.viewer = self._proxy

    async def _proxy(self, request: Any) -> Any:
        if self._app_is_there:
            return await self._viewer(request)
        socket = web.WebSocketResponse()
        await socket.prepare(request)
        if self._held is None:
            await socket.close()
        else:
            self._held = socket
            async for _ in socket:  # the page sends its size
                pass
        return socket

    async def shows(self, script: str) -> bool:
        async def check() -> bool:
            return bool(await self.user.evaluate(script))

        return await _comes_true(check)

    async def has_taken(self, *events: dict[str, Any]) -> bool:
        """Wait until these are the inputs that Google's page got."""
        act = self.login.browser.act

        async def check() -> bool:
            return [call.args[0] for call in act.await_args_list] == [*events]

        return await _comes_true(check)

    async def cut(self) -> None:
        """Break the connection; what is still on its way then is lost."""
        self._app_is_there = False
        await self.login.browser.viewer.close()
        assert await self.shows(RESTORED)

    async def hold(self) -> None:
        self._app_is_there = False
        self._held = False

        async def is_held() -> bool:
            # Not one that is just being closed.
            return self._held is not False

        assert await _comes_true(is_held)
        assert await self.shows("socket.readyState === 1")

    async def restore(self) -> None:
        self._app_is_there = True
        if self._held is not None:
            await self._held.close()
            self._held = None
        assert await self.shows(f"heard && !{RESTORED}")


@asynccontextmanager
async def _interrupted(step: int) -> AsyncIterator[_Interrupted]:
    module = _load()
    login = module.Login(allowed="127.0.0.1")
    login.browser.fit = AsyncMock()
    login.browser.act = AsyncMock()
    page = _Interrupted(login)
    await login.report(step=step)
    async with _users(module, login, 1) as (url, (page.user,)):
        await page.user.send("Page.navigate", url=url)
        await asyncio.wait_for(login.opened.wait(), PATIENCE_S)
        await login.browser.tell(image=PICTURE)
        assert await page.shows("!view.hidden && note.hidden")
        yield page


@needs_chrome
@pytest.mark.asyncio
async def test_the_user_reads_that_the_connection_is_lost(socket_enabled: None) -> None:
    """And afterwards that an input is missing, until the user goes on."""
    async with _interrupted(1) as page:
        evaluate = page.user.evaluate
        assert await evaluate(f"{BAR} === ''")
        await page.cut()
        assert await evaluate("send({scroll: [1, 2, 3]})") is False
        await page.restore()
        assert await evaluate(f"{BAR} === ''")  # nothing is missing

        await page.cut()
        for event in ("press: [1, 2]", "release: [1, 2]", "text: 'lost'"):
            assert await evaluate(f"send({{{event}}})") is False
        await page.restore()
        assert await evaluate(MISSING)
        assert await evaluate("send({release: [1, 2]})") is True
        # It would land in the field before the lost tap.
        assert await evaluate("send({text: 'astray'})") is False
        assert await evaluate(MISSING)
        assert await evaluate("send({tap: [3, 4]})") is True
        assert await evaluate(f"{BAR} === ''")
        assert await evaluate("send({text: 'b'})") is True
        assert await page.has_taken({"tap": [3, 4]}, {"text": "b"})

        await page.cut()
        await page.hold()
        assert await evaluate("send({text: 'half a '})") is False
        await page.restore()
        assert await evaluate(MISSING)
        assert await evaluate("send({text: 'c'})") is True  # the field is the same
        assert await evaluate(MISSING)  # one more key does not bring it back
        assert await evaluate("send({press: [5, 6]})") is True
        assert await evaluate(f"{BAR} === ''")

        taken = {"tap": [3, 4]}, {"text": "b"}, {"text": "c"}, {"press": [5, 6]}
        assert await page.has_taken(*taken)

        # A pattern that lacks a part.
        await page.cut()
        assert await evaluate("send({move: [7, 8]})") is False
        await page.restore()
        assert await evaluate("send({release: [7, 8]})") is True
        assert await evaluate(MISSING)

        taken = *taken, {"release": [7, 8]}
        assert await page.has_taken(*taken)

        # The end of one.
        assert await evaluate("send({press: [1, 1]})") is True
        assert await evaluate(f"{BAR} === ''")
        taken = *taken, {"press": [1, 1]}
        assert await page.has_taken(*taken)
        await page.cut()
        assert await evaluate("send({release: [1, 1]})") is False
        await page.restore()
        assert await evaluate(MISSING)
        assert await evaluate("send({key: 'Backspace'})") is True
        assert await evaluate(MISSING)
        # Whoever has only a keyboard goes on with one of these.
        for key in ("Tab", "Enter"):
            assert await evaluate(f"send({{key: '{key}'}})") is True
            assert await evaluate(f"{BAR} === ''")
            await page.cut()
            assert await evaluate("send({text: 'lost'})") is False
            await page.restore()
            assert await evaluate(MISSING)
        await page.cut()
        assert await evaluate("send({tap: [1, 1]})") is False
        await page.restore()
        assert await evaluate("send({key: 'Enter'})") is False  # the wrong field
        assert await evaluate(MISSING)


@needs_chrome
@pytest.mark.asyncio
async def test_an_address_that_was_not_sent_is_asked_for_again(
    socket_enabled: None,
) -> None:
    """The question stays open, and would look answered."""
    async with _interrupted(1) as page:
        await page.login.report(step=1, ask_address=True)
        assert await page.shows("!!note.querySelector('input')")
        await page.user.evaluate(f"note.querySelector('input').value = '{ANN}'")
        await page.cut()
        await page.user.evaluate("note.querySelector('button').click()")
        assert await page.user.evaluate("$('hint').textContent.includes('not sent')")
        await page.restore()
        await page.user.evaluate("note.querySelector('button').click()")
        assert await page.user.evaluate("$('hint').textContent === ''")
        assert await asyncio.wait_for(page.login.address, PATIENCE_S) == ANN


@needs_chrome
@pytest.mark.asyncio
async def test_a_page_that_was_never_connected_misses_nothing(
    socket_enabled: None,
) -> None:
    """There was no picture yet that the user could have meant."""
    module = _load()
    login = module.Login(allowed="127.0.0.1")
    page = _Interrupted(login)
    async with _users(module, login, 1) as (url, (page.user,)):
        page._app_is_there = False
        await page.user.send("Page.navigate", url=url)
        await page.hold()
        assert await page.user.evaluate("send({key: 'Tab'})") is False
        assert await page.user.evaluate(f"{BAR} === ''")
        await page.restore()


@needs_chrome
@pytest.mark.asyncio
async def test_skip_is_only_announced_when_it_was_sent(socket_enabled: None) -> None:
    """The user would wait for an end that does not come."""
    async with _interrupted(3) as page:
        await page.cut()
        await page.user.evaluate("$('skip').click()")
        assert await page.user.evaluate("note.hidden")
        await page.restore()
        assert not page.login.skipped.is_set()
        await page.cut()
        assert await page.user.evaluate("send({key: 'Tab'})") is False
        await page.restore()
        assert await page.user.evaluate(MISSING)
        await page.user.evaluate("$('skip').click()")
        assert await page.user.evaluate(f"{BAR} === ''")  # nothing left to check
        assert await page.user.evaluate("note.textContent.startsWith('Finishing')")
        await asyncio.wait_for(page.login.skipped.wait(), PATIENCE_S)
