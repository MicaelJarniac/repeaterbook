"""Live API integration tests.

These hit repeaterbook.com over the network, so they are disabled by default.
They query small regions and pause between requests to stay gentle on the API.

Enable with:

  REPEATERBOOK_LIVE=1 REPEATERBOOK=<rbuapp_token> uv run pytest -q -m integration
"""

from __future__ import annotations

import os
import time
from typing import TYPE_CHECKING

import pycountry
import pytest

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path as StdPath

from anyio import Path
from yarl import URL

from repeaterbook.exceptions import RepeaterBookAPIError, RepeaterBookForbiddenError
from repeaterbook.models import ExportQuery, Mode
from repeaterbook.services import RepeaterBookAPI, json_to_model

_NA_SAMPLE_SIZE = 200
_COOLDOWN_SECONDS = 2
_SMALL_NA_STATE_ID = "44"
_SMALL_ROW_COUNTRY = "Luxembourg"


def _live_enabled() -> bool:
    return os.environ.get("REPEATERBOOK_LIVE", "").lower() in {"1", "true", "yes"}


pytestmark = pytest.mark.skipif(
    not _live_enabled(), reason="Set REPEATERBOOK_LIVE=1 to run live integration tests"
)


@pytest.fixture(autouse=True)
def _cooldown() -> Iterator[None]:
    """Pause after each live test to be gentle on the API."""
    yield
    if os.environ.get("REPEATERBOOK"):
        time.sleep(_COOLDOWN_SECONDS)


@pytest.fixture
def live_token() -> str:
    """Return the RepeaterBook API token, or skip when it is not configured."""
    token = os.environ.get("REPEATERBOOK")
    if not token:
        pytest.skip("Set REPEATERBOOK=<token> to run live integration tests")
    return token


@pytest.fixture
def live_api(live_token: str, tmp_path: StdPath) -> RepeaterBookAPI:
    """Authenticated client using the library's default (approved) identity."""
    return RepeaterBookAPI(app_token=live_token, working_dir=Path(tmp_path))


@pytest.mark.integration
@pytest.mark.anyio
async def test_live_export_rejects_unapproved_user_agent(
    live_token: str,
    tmp_path: StdPath,
) -> None:
    """Test a contact other than the default returns 403 ua_mismatch.

    Pins an undocumented remote constraint: RepeaterBook matches the approved
    application's User-Agent literally. A failure here is not necessarily a
    regression on our side -- it may mean the policy was relaxed.
    """
    api = RepeaterBookAPI(
        app_token=live_token,
        app_contact="unapproved@example.com",
        working_dir=Path(tmp_path),
    )
    url = URL("https://www.repeaterbook.com/api/export.php") % {
        "state_id": _SMALL_NA_STATE_ID,
        "country": "United States",
    }

    with pytest.raises(RepeaterBookForbiddenError, match="ua_mismatch"):
        await api.export_json(url)


@pytest.mark.integration
@pytest.mark.anyio
async def test_live_export_north_america_parses(live_api: RepeaterBookAPI) -> None:
    """A small North-America export authenticates, downloads, and parses."""
    url = URL("https://www.repeaterbook.com/api/export.php") % {
        "state_id": _SMALL_NA_STATE_ID,
        "country": "United States",
    }

    payload = await live_api.export_json(url)
    assert payload["count"] == len(payload["results"])
    assert payload["count"] > 0

    for row in payload["results"][:_NA_SAMPLE_SIZE]:
        rep = json_to_model(row)
        assert rep.country in {"United States", "USA", "United States of America"}


@pytest.mark.integration
@pytest.mark.anyio
async def test_live_export_row_parses(live_api: RepeaterBookAPI) -> None:
    """A small rest-of-world export authenticates, downloads, and parses."""
    country = pycountry.countries.lookup(_SMALL_ROW_COUNTRY)
    reps = await live_api.download(ExportQuery(countries=frozenset({country})))

    assert all(r.country for r in reps)


@pytest.mark.integration
@pytest.mark.anyio
async def test_live_emergency_fields_are_strictly_yes_or_no(
    live_api: RepeaterBookAPI,
) -> None:
    """Pins the wire vocabulary the tri-state decoding depends on.

    The offline suite asserts that `"Yes"`/`"No"` decode to True/False, but it
    cannot notice the API growing a third spelling. This can: if RepeaterBook
    ever sends a free-form value, every row carrying it decodes to None and
    this fails, rather than the value silently vanishing.
    """
    url = URL("https://www.repeaterbook.com/api/export.php") % {
        "state_id": _SMALL_NA_STATE_ID,
        "country": "United States",
    }
    payload = await live_api.export_json(url)
    rows = payload["results"][:_NA_SAMPLE_SIZE]
    assert rows, "expected a non-empty North America export"

    for key in ("ARES", "RACES", "SKYWARN", "CANWARN"):
        values = {row.get(key) for row in rows}  # type: ignore[misc]
        assert values <= {"Yes", "No"}, f"unexpected {key} values: {values}"


@pytest.mark.integration
@pytest.mark.anyio
async def test_live_row_export_omits_emergency_fields(
    live_api: RepeaterBookAPI,
) -> None:
    """Pins the third state: rest-of-world never reports these at all.

    This is what makes `None` mean "unknown" rather than "not supported". If
    the ROW endpoint ever starts sending them, the distinction stops being
    load-bearing and this fails to say so.
    """
    country = pycountry.countries.lookup(_SMALL_ROW_COUNTRY)
    (url,) = live_api.urls_export(ExportQuery(countries=frozenset({country})))
    payload = await live_api.export_json(url)
    rows = payload["results"]
    assert rows, "expected a non-empty rest-of-world export"

    for key in ("ARES", "RACES", "SKYWARN", "CANWARN"):
        assert all(key not in row for row in rows), f"ROW export now sends {key}"


@pytest.mark.integration
@pytest.mark.anyio
async def test_live_auth_accepts_different_app_version(
    live_token: str,
    tmp_path: StdPath,
) -> None:
    """Probe whether the token authenticates under a different app version.

    The token is expected to be locked to the app name/pattern (version
    flexible), but that is not guaranteed, so a rejection is reported via skip
    rather than failing the suite.
    """
    api = RepeaterBookAPI(
        app_token=live_token,
        app_version="0.0.0-version-probe",
        working_dir=Path(tmp_path),
    )
    url = URL("https://www.repeaterbook.com/api/export.php") % {
        "state_id": _SMALL_NA_STATE_ID,
        "country": "United States",
    }

    try:
        payload = await api.export_json(url)
    except RepeaterBookAPIError as e:
        pytest.skip(f"Token rejected a different app_version: {e}")

    assert payload["count"] == len(payload["results"])


@pytest.mark.integration
@pytest.mark.anyio
async def test_smart_routing_na_only_via_state_id(live_api: RepeaterBookAPI) -> None:
    """A small state_id query routes only to the NA endpoint and downloads."""
    query = ExportQuery(state_ids=frozenset({_SMALL_NA_STATE_ID}))
    urls = live_api.urls_export(query)

    assert len(urls) == 1
    url_str = str(next(iter(urls)))
    assert "export.php" in url_str
    assert "exportROW" not in url_str
    assert f"state_id={_SMALL_NA_STATE_ID}" in url_str

    reps = await live_api.download(query)
    assert all(r.state_id == _SMALL_NA_STATE_ID for r in reps)


@pytest.mark.integration
@pytest.mark.anyio
async def test_smart_routing_row_only_via_region(live_api: RepeaterBookAPI) -> None:
    """A region query routes only to the ROW endpoint.

    Regions cover whole continents, so this asserts routing only and skips the
    (large) live download.
    """
    query = ExportQuery(regions=frozenset({"South America"}))
    urls = live_api.urls_export(query)

    assert len(urls) == 1
    url_str = str(next(iter(urls)))
    assert "exportROW.php" in url_str
    assert "export.php?" not in url_str
    assert "South+America" in url_str


@pytest.mark.integration
@pytest.mark.anyio
async def test_smart_routing_na_country_only(live_api: RepeaterBookAPI) -> None:
    """A NA country query routes only to the NA endpoint."""
    us = pycountry.countries.lookup("United States")
    query = ExportQuery(
        countries=frozenset({us}),
        state_ids=frozenset({_SMALL_NA_STATE_ID}),
    )
    urls = live_api.urls_export(query)

    assert len(urls) == 1
    url_str = str(next(iter(urls)))
    assert "export.php" in url_str
    assert "exportROW" not in url_str


@pytest.mark.integration
@pytest.mark.anyio
async def test_smart_routing_row_country_only(live_api: RepeaterBookAPI) -> None:
    """A ROW country query routes only to the ROW endpoint."""
    country = pycountry.countries.lookup(_SMALL_ROW_COUNTRY)
    query = ExportQuery(countries=frozenset({country}))
    urls = live_api.urls_export(query)

    assert len(urls) == 1
    url_str = str(next(iter(urls)))
    assert "exportROW.php" in url_str


@pytest.mark.integration
@pytest.mark.anyio
async def test_smart_routing_mixed_countries_both_endpoints(
    live_api: RepeaterBookAPI,
) -> None:
    """A mixed NA and ROW country query routes to both endpoints."""
    us = pycountry.countries.lookup("United States")
    country = pycountry.countries.lookup(_SMALL_ROW_COUNTRY)
    query = ExportQuery(countries=frozenset({us, country}))
    urls = live_api.urls_export(query)

    assert len(urls) == 2
    url_strs = [str(url) for url in urls]
    assert any("export.php" in u and "exportROW" not in u for u in url_strs)
    assert any("exportROW.php" in u for u in url_strs)


@pytest.mark.integration
@pytest.mark.anyio
async def test_smart_routing_empty_query_both_endpoints(
    live_api: RepeaterBookAPI,
) -> None:
    """An empty query routes to both endpoints."""
    urls = live_api.urls_export(ExportQuery())

    assert len(urls) == 2
    url_strs = [str(url) for url in urls]
    assert any("export.php" in u and "exportROW" not in u for u in url_strs)
    assert any("exportROW.php" in u for u in url_strs)


@pytest.mark.integration
@pytest.mark.anyio
async def test_smart_routing_mode_filter_both_endpoints(
    live_api: RepeaterBookAPI,
) -> None:
    """A mode-only query (common filter) routes to both endpoints."""
    urls = live_api.urls_export(ExportQuery(modes=frozenset({Mode.DMR})))

    assert len(urls) == 2
    url_strs = [str(url) for url in urls]
    assert all("DMR" in u for u in url_strs)
