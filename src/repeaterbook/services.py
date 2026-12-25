"""Services."""

from __future__ import annotations

__all__: tuple[str, ...] = (
    "CACHE_ENTRY_PREFIX",
    "ROW_ERRORS",
    "STATUS_MAP",
    "USE_MAP",
    "RepeaterBookAPI",
    "fetch_json",
    "json_to_model",
    "json_to_models",
    "row_label",
)

import asyncio
import email.utils
import hashlib
import json
import time
from contextlib import contextmanager, suppress
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, ClassVar, Final, NotRequired, TypedDict, cast

import aiohttp
import attrs
from anyio import Path
from loguru import logger
from pydantic import SecretStr
from tqdm import tqdm
from yarl import URL

from repeaterbook.exceptions import (
    RepeaterBookAPIError,
    RepeaterBookCacheError,
    RepeaterBookForbiddenError,
    RepeaterBookRateLimitError,
    RepeaterBookRowError,
    RepeaterBookUnauthorizedError,
    RepeaterBookValidationError,
)
from repeaterbook.models import (
    Emergency,
    EmergencyJSON,
    ExportJSON,
    ExportNorthAmericaQuery,
    ExportQuery,
    ExportWorldQuery,
    Mode,
    ModeJSON,
    Repeater,
    RepeaterJSON,
    ServiceType,
    ServiceTypeJSON,
    Status,
    Use,
    parse_flag,
    parse_yes_no,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Mapping


IdentityHeaders = TypedDict(
    "IdentityHeaders",
    {
        "User-Agent": str,
        "X-RB-App-Token": NotRequired[str],
    },
)


def _parse_api_error(body_text: str) -> tuple[str | None, str | None]:
    """Parse an API error code and message from a response body."""
    try:
        data = json.loads(body_text)
    except json.JSONDecodeError:
        return None, body_text.strip() or None
    if not isinstance(data, dict):
        return None, body_text.strip() or None
    error_code = data.get("error_code")
    message = data.get("message")
    return (
        error_code if isinstance(error_code, str) else None,
        message if isinstance(message, str) else None,
    )


def _parse_retry_after(headers: Mapping[str, str]) -> float | None:
    """Parse a Retry-After header as a delay in seconds."""
    value = headers.get("Retry-After")
    if value is None:
        return None
    try:
        return float(value)
    except ValueError:
        parsed = email.utils.parsedate_tz(value)
        if parsed is None:
            return None
        return max(0.0, email.utils.mktime_tz(parsed) - time.time())


def _error_for(
    status: int,
    body_text: str,
    url: URL,
    headers: Mapping[str, str],
) -> RepeaterBookAPIError:
    """Build the structured exception corresponding to an HTTP error response."""
    error_code, message = _parse_api_error(body_text)
    msg = message or f"HTTP {status}"
    if status == HTTPStatus.UNAUTHORIZED:
        return RepeaterBookUnauthorizedError(
            msg,
            status_code=status,
            error_code=error_code,
            url=str(url),
            body=body_text,
        )
    if status == HTTPStatus.FORBIDDEN:
        return RepeaterBookForbiddenError(
            msg,
            status_code=status,
            error_code=error_code,
            url=str(url),
            body=body_text,
        )
    if status == HTTPStatus.TOO_MANY_REQUESTS:
        return RepeaterBookRateLimitError(
            msg,
            status_code=status,
            error_code=error_code,
            url=str(url),
            body=body_text,
            retry_after=_parse_retry_after(headers),
        )
    return RepeaterBookAPIError(
        msg,
        status_code=status,
        error_code=error_code,
        url=str(url),
        body=body_text,
    )


@contextmanager
def _cache_errors(operation: str, path: Path) -> Iterator[None]:
    """Surface `OSError` from a cache operation as `RepeaterBookCacheError`.

    A full disk or a read-only working directory is a library-level failure,
    and the public exception hierarchy promises it under a single name.

    `aiohttp.ClientOSError` is re-raised untouched: it subclasses `OSError`,
    but a connection dropped mid-stream is a *transport* failure that happens
    to occur while the cache file is open, not a cache failure.

    Args:
        operation: What was being attempted, for the error message.
        path: The cache path involved, for the error message.

    Yields:
        None. The wrapped block runs inside the handler.

    Raises:
        RepeaterBookCacheError: If the block raises `OSError`.
    """
    try:
        yield
    except aiohttp.ClientOSError:
        raise
    except OSError as exc:
        msg = f"Failed to {operation} cache file {path}: {exc}"
        raise RepeaterBookCacheError(msg) from exc


async def _download_to_cache(
    url: URL,
    *,
    headers: IdentityHeaders | None,
    cache_file: Path,
    temp_file: Path,
    chunk_size: int,
) -> None:
    """Stream `url` into `temp_file`, then atomically rename it to `cache_file`.

    Raises:
        RepeaterBookAPIError: If the response is an HTTP error or a redirect.
        RepeaterBookCacheError: If the entry cannot be written or committed.
    """
    async with (
        aiohttp.ClientSession(
            headers=cast("dict[str, str] | None", headers)
        ) as session,
        # Never follow redirects: aiohttp would resend X-RB-App-Token, a custom
        # header, to whatever host `Location` names.
        session.get(url, allow_redirects=False) as response,
    ):
        if HTTPStatus.MULTIPLE_CHOICES <= response.status < HTTPStatus.BAD_REQUEST:
            # `Location` is left out: it is server-controlled and may echo secrets.
            msg = "Unexpected redirect; request stopped"
            raise RepeaterBookAPIError(
                msg,
                status_code=response.status,
                url=str(url),
            )
        if response.status >= HTTPStatus.BAD_REQUEST:
            body_text = await response.text()
            raise _error_for(response.status, body_text, url, response.headers)
        # Write to temp file first for atomic cache updates. The context
        # manager spans the close, not just the writes: a buffered write on a
        # full disk can fail at flush time.
        with _cache_errors("write", temp_file):
            async with await temp_file.open("wb") as f:
                with tqdm(
                    total=response.content_length,
                    unit="B",
                    unit_scale=True,
                ) as progress:
                    async for chunk in response.content.iter_chunked(chunk_size):
                        await f.write(chunk)
                        progress.update(len(chunk))

    # Atomic rename from temp file to cache file. This prevents race conditions
    # where concurrent requests might read a partially written cache file.
    with _cache_errors("commit", temp_file):
        await temp_file.rename(cache_file)


# Cache entries are `api_cache_<sha256 of the URL>.json`, written via a sibling
# `.tmp`. One prefix shared by the writer and by `RepeaterBookAPI.clear_cache`,
# so what one creates the other is guaranteed to recognise.
CACHE_ENTRY_PREFIX: Final[str] = "api_cache_"


async def fetch_json(
    url: URL,
    *,
    headers: IdentityHeaders | None = None,
    cache_dir: Path | None = None,
    max_cache_age: timedelta = timedelta(seconds=3600),
    chunk_size: int = 1024,
) -> Any:  # noqa: ANN401 - json.loads() returns Any; validation done by callers
    """Fetches JSON data from the specified URL using a streaming response.

    - If a cached copy exists and is recent (not older than max_cache_age seconds) and
      not forced, it loads and returns the cached data.
    - Otherwise, it streams the data in chunks while displaying a progress bar, caches
      it, and returns the parsed JSON data.

    A cache entry that is missing or unparseable is treated as a miss and refetched.
    A failure to *write* the cache is an error, not a miss, and is raised as
    `RepeaterBookCacheError` -- returning data the caller believes was cached
    would silently refetch on every subsequent call.

    Redirects are never followed, so credentials in `headers` only ever reach the
    host in `url`.

    Raises:
        RepeaterBookAPIError: If the response is an HTTP error or a redirect.
        RepeaterBookCacheError: If the cache entry cannot be written or read back.
    """
    # Create a unique filename for caching based on the URL hash.
    if cache_dir is None:
        cache_dir = Path()
    hashed_url = hashlib.sha256(str(url).encode("utf-8")).hexdigest()
    cache_file = cache_dir / f"{CACHE_ENTRY_PREFIX}{hashed_url}.json"
    temp_file = cache_dir / f"{CACHE_ENTRY_PREFIX}{hashed_url}.tmp"

    # Check if fresh cached data exists using a single stat call.
    with suppress(FileNotFoundError, json.JSONDecodeError):
        stat = await cache_file.stat()
        file_age = time.time() - stat.st_mtime
        if file_age < max_cache_age.total_seconds():
            logger.info("Using cached data.")
            return json.loads(await cache_file.read_text(encoding="utf-8"))

    # Cache doesn't exist or is invalid, continue to fetch
    logger.info("Fetching new data from API...")
    try:
        await _download_to_cache(
            url,
            headers=headers,
            cache_file=cache_file,
            temp_file=temp_file,
            chunk_size=chunk_size,
        )
    except BaseException:
        # Never leave a partial .tmp behind. It is not named as a cache entry
        # so it would never be read, only accumulate. Cleanup failure is
        # suppressed so it cannot mask the error that got us here.
        with suppress(OSError):
            await temp_file.unlink(missing_ok=True)
        raise

    # After saving the file, load and parse the JSON data.
    with _cache_errors("read back", cache_file):
        return json.loads(await cache_file.read_text(encoding="utf-8"))


USE_MAP: Final[dict[str, Use]] = {
    "OPEN": Use.OPEN,
    "PRIVATE": Use.PRIVATE,
    "CLOSED": Use.CLOSED,
    "": Use.OPEN,  # Some export payloads include empty Use; treat as OPEN.
}

STATUS_MAP: Final[dict[str, Status]] = {
    "Off-air": Status.OFF_AIR,
    "On-air": Status.ON_AIR,
    "Unknown": Status.UNKNOWN,
}


def parse_date(date_str: str) -> date:
    """Parses a date string in the format YYYY-MM-DD."""
    try:
        return date.fromisoformat(date_str)
    except ValueError:
        return date.min


def json_to_model(j: RepeaterJSON, /) -> Repeater:
    """Converts a JSON object to a Repeater model.

    RepeaterBook export payloads vary slightly between endpoints.

    - `exportROW.php` may include extra keys like `sponsor`.
    - `export.php` (North America) includes keys like `County`/`ARES`/… and may omit
      `Region`.

    This function should be resilient to those differences.
    """

    def s(key: str) -> str:
        """Safely parse RepeaterBook string fields."""
        v = j.get(key, "")
        return "" if v is None else str(v)

    def d(key: str) -> Decimal:
        """Safely parse RepeaterBook decimal fields."""
        v = j.get(key)
        if v is None:
            msg = f"Missing required decimal field: {key}"
            raise ValueError(msg)
        return Decimal(str(v))

    def b(key: str, *, default: bool = False) -> bool:
        """Parse RepeaterBook boolean-ish fields.

        RepeaterBook uses a mix of "Yes"/"No" strings and 1/0 ints.
        Missing/unknown values fall back to `default`. The decoding itself is
        `parse_flag`; this wrapper only adds the field name to the error.
        """
        try:
            return parse_flag(j.get(key), default=default)
        except TypeError as exc:
            msg = f"Invalid type for boolean field {key}: {type(j.get(key))}"
            raise TypeError(msg) from exc

    def parse_fm_bandwidth(value: str) -> Decimal | None:
        """Parse FM Bandwidth field, which may include " kHz" suffix."""
        return Decimal(value.replace(" kHz", "")) if value else None

    return Repeater.model_validate(
        Repeater(
            state_id=s("State ID"),
            repeater_id=int(j.get("Rptr ID", 0) or 0),
            frequency=d("Frequency"),
            input_frequency=d("Input Freq"),
            pl_ctcss_uplink=s("PL") or None,
            pl_ctcss_tsq_downlink=s("TSQ") or None,
            location_nearest_city=s("Nearest City"),
            landmark=s("Landmark") or None,
            region=j.get("Region"),
            country=s("Country") or None,
            county=s("County") or None,
            state=s("State") or None,
            latitude=d("Lat"),
            longitude=d("Long"),
            precise=b("Precise", default=False),
            callsign=s("Callsign") or None,
            use_membership=USE_MAP.get(s("Use"), Use.OPEN),
            operational_status=STATUS_MAP.get(s("Operational Status"), Status.UNKNOWN),
            # Tri-state, not `b()`: absent means unknown here, not False.
            ares=parse_yes_no(j.get("ARES")),
            races=parse_yes_no(j.get("RACES")),
            skywarn=parse_yes_no(j.get("SKYWARN")),
            canwarn=parse_yes_no(j.get("CANWARN")),
            allstar_node=s("AllStar Node") or None,
            echolink_node=s("EchoLink Node") or None,
            irlp_node=s("IRLP Node") or None,
            wires_node=s("Wires Node") or None,
            analog_capable=b("FM Analog", default=False),
            fm_bandwidth=parse_fm_bandwidth(s("FM Bandwidth")),
            dmr_capable=b("DMR", default=False),
            dmr_color_code=s("DMR Color Code") or None,
            dmr_id=s("DMR ID") or None,
            d_star_capable=b("D-Star", default=False),
            nxdn_capable=b("NXDN", default=False),
            apco_p_25_capable=b("APCO P-25", default=False),
            p_25_nac=s("P-25 NAC") or None,
            m17_capable=b("M17", default=False),
            m17_can=s("M17 CAN") or None,
            tetra_capable=b("Tetra", default=False),
            tetra_mcc=s("Tetra MCC") or None,
            tetra_mnc=s("Tetra MNC") or None,
            yaesu_system_fusion_capable=b("System Fusion", default=False),
            ysf_digital_id_downlink=None,
            ysf_digital_id_uplink=None,
            ysf_dsc=None,
            notes=s("Notes") or None,
            last_update=parse_date(s("Last Update")),
        )
    )


# Everything a single malformed row can realistically throw on its way to a
# Repeater. Pydantic's ValidationError is a ValueError, and so is the ValueError
# raised for a missing decimal; InvalidOperation (an ArithmeticError) comes from
# Decimal() on unparseable text; TypeError from a boolean field of the wrong
# type; LookupError from an unexpected enum key. Deliberately not
# `Exception`: a bug in our own mapping code should still surface loudly rather
# than quietly costing the caller a record.
ROW_ERRORS: Final[tuple[type[Exception], ...]] = (
    ValueError,
    InvalidOperation,
    TypeError,
    LookupError,
)


def row_label(j: RepeaterJSON, /) -> str:
    """Best-effort human identifier for an export row, for logs and errors.

    Renders as `"<State ID>:<Rptr ID> (<Callsign>)"`, omitting whatever the row
    does not carry, and falling back to `"<unidentified>"` for a row with none
    of the three.
    """
    state_id = j.get("State ID")
    repeater_id = j.get("Rptr ID")
    callsign = j.get("Callsign")

    parts = [str(part) for part in (state_id, repeater_id) if part not in (None, "")]
    ident = ":".join(parts)
    if callsign:
        ident = f"{ident} ({callsign})" if ident else f"({callsign})"
    return ident or "<unidentified>"


def json_to_models(
    results: Iterable[RepeaterJSON],
    /,
    *,
    strict: bool = False,
    skipped: list[RepeaterBookRowError] | None = None,
) -> list[Repeater]:
    """Convert export rows to `Repeater` models, tolerating unmodellable rows.

    RepeaterBook's data is community-maintained, so a batch occasionally
    contains a row that cannot be modelled -- a zero input frequency, an
    out-of-range coordinate, a missing frequency. Converting the batch
    all-or-nothing means one such row discards every good record alongside it.

    Args:
        results: Raw export rows.
        strict: When True, re-raise the first unmodellable row as a
            `RepeaterBookRowError` instead of skipping it.
        skipped: Optional list to collect a `RepeaterBookRowError` per skipped
            row. Lets a caller inspect what was dropped without scraping logs.

    Returns:
        The successfully converted repeaters, in input order.

    Raises:
        RepeaterBookRowError: If `strict` is True and a row cannot be
            converted.
    """
    repeaters: list[Repeater] = []
    errors: list[RepeaterBookRowError] = []

    for result in results:
        try:
            repeaters.append(json_to_model(result))
        except ROW_ERRORS as exc:
            label = row_label(result)
            error = RepeaterBookRowError(str(exc), row=result, label=label)
            if strict:
                raise error from exc
            errors.append(error)
            logger.warning(f"Skipping unmodellable repeater {label}: {exc}")

    if errors:
        labels = ", ".join(str(error.label) for error in errors)
        logger.warning(
            f"Skipped {len(errors)} unmodellable of {len(errors) + len(repeaters)} "
            f"repeaters: {labels}"
        )
    if skipped is not None:
        skipped.extend(errors)

    return repeaters


def _to_secret(value: SecretStr | str) -> SecretStr:
    """Wrap a bare token string in a SecretStr, leaving an existing one alone."""
    return value if isinstance(value, SecretStr) else SecretStr(value)


@attrs.frozen
class RepeaterBookAPI:
    """Unofficial client for the RepeaterBook.com API.

    Must read https://repeaterbook.com/wiki/doku.php?id=api before using.

    Live exports need an approved token, and the User-Agent it was approved with.

    Using this client directly (your own scripts, notebooks, or the bundled MCP
    server): it is approved as "RepeaterBook Python Client" (App #114). Log in
    to your RepeaterBook account, open https://www.repeaterbook.com/user/api_apps.php,
    find App #114, and generate a token for it. The default User-Agent matches.

    Building a separate application on top of this library: App #114's approval
    does not cover it. Request approval for your application at
    https://www.repeaterbook.com/api/token_request.php, then pass its exact
    approved User-Agent as `user_agent` together with a token issued for it as
    `app_token`. Do not send your users to App #114.

    Attributes:
        base_url: The RepeaterBook API base URL. Must be the canonical `www`
            host: the bare domain redirects, and redirects are not followed.
        app_name: Application name for User-Agent header. Leave at the default
            when using App #114.
        app_version: Application version for User-Agent header. Leave at the
            default when using App #114.
        app_contact: Contact information for User-Agent header. Leave at the
            default when using App #114 -- the API matches an approved
            application's User-Agent literally, so setting this to your own
            address returns 403 ua_mismatch.
        user_agent: Complete User-Agent header, sent verbatim in place of the
            one built from app_name/app_version/app_contact. Set it to the exact
            value approved for your own separate application.
        app_token: Optional RepeaterBook API token, sent via the
            X-RB-App-Token header. Live exports require an approved token as of
            RepeaterBook's 2026-03-03 API policy: a per-user rbuapp_ token for
            App #114, or whichever type was approved for your own application.
            Held as a `SecretStr` so it is masked in reprs and logs; a plain
            `str` is accepted and wrapped.
        working_dir: Directory for cache and database files.
        max_cache_age: Maximum age of cached API responses before refresh.
            Defaults to 1 hour.
        max_count: Maximum expected results per API request. Used to warn
            when response may have been trimmed. Defaults to 3500.
    """

    base_url: URL = attrs.Factory(lambda: URL("https://www.repeaterbook.com"))
    app_name: str = "RepeaterBook Python Client"
    # Hard-coded rather than the package __version__: RepeaterBook approves API
    # tokens against a specific User-Agent (including the version), so deriving
    # this from the installed package would change the UA on every release and
    # break already-approved tokens. Bump it deliberately, only in lockstep with
    # the User-Agent registered with RepeaterBook.
    app_version: str = "0.6.0"
    app_contact: str = "micael@jarniac.dev"
    # Blank is rejected rather than treated as unset, which would silently fall
    # back to App #114's identity.
    user_agent: str | None = attrs.field(
        default=None,
        kw_only=True,
        validator=attrs.validators.optional(attrs.validators.matches_re(r".*\S.*")),
    )
    # repr=False and SecretStr are belt and braces: the former keeps the token
    # out of attrs' own repr, the latter out of anything that formats the
    # field value directly.
    app_token: SecretStr | None = attrs.field(
        default=None,
        repr=False,
        converter=attrs.converters.optional(_to_secret),
    )

    working_dir: Path = attrs.Factory(Path)

    max_cache_age: timedelta = timedelta(hours=1)
    max_count: int = 3500

    @property
    def _cache_path(self) -> Path:
        """Where the response cache lives, whether or not it exists yet."""
        return self.working_dir / ".repeaterbook_cache"

    async def cache_dir(self) -> Path:
        """Cache directory for API responses.

        Returns:
            The cache directory, created if it did not already exist.

        Raises:
            RepeaterBookCacheError: If the directory cannot be created, e.g. a
                read-only working directory.
        """
        cache = self._cache_path
        if not await cache.exists():
            logger.info("Creating cache directory.")
            with _cache_errors("create", cache):
                await cache.mkdir(parents=True, exist_ok=True)
            gitignore = cache / ".gitignore"
            if not await gitignore.exists():
                logger.info("Creating .gitignore file.")
                # Best-effort: the .gitignore is a courtesy to keep the cache
                # out of a caller's repo, not something to fail a fetch over.
                with suppress(OSError):
                    await gitignore.write_text("*\n", encoding="utf-8")
        return cache

    async def clear_cache(self) -> int:
        """Delete every cached API response, forcing the next export to hit the network.

        Only the entries `fetch_json` writes are removed. The directory itself,
        its `.gitignore`, and anything else a caller may have put there are
        left alone. A cache directory that does not exist yet is not created.

        This is independent of the local database: `RepeaterBook.truncate` empties
        the store, and this empties the cache that would otherwise refill it
        with the same data. Clear both to guarantee a genuine re-download.

        Returns:
            The number of cached responses removed.

        Raises:
            RepeaterBookCacheError: If an entry cannot be removed, e.g. a
                read-only cache directory.
        """
        # Not `cache_dir()`: that creates the directory, and clearing a cache
        # that was never written should not leave one behind.
        removed = 0
        # Sweep stray `.tmp` files along with the committed `.json` entries. A
        # `.tmp` is only left behind by a hard crash mid-download and is never
        # read, but nothing else reclaims it. Only committed entries count as
        # responses, so a leftover temp does not inflate the number reported.
        async for entry in self._cache_path.glob(f"{CACHE_ENTRY_PREFIX}*"):
            with _cache_errors("remove", entry):
                await entry.unlink()
            if entry.suffix == ".json":
                removed += 1
        logger.info(f"Cleared {removed} cached API responses.")
        return removed

    @property
    def headers(self) -> IdentityHeaders:
        """HTTP headers for API requests."""
        user_agent = self.user_agent
        if user_agent is None:
            user_agent = f"{self.app_name}/{self.app_version} (+{self.app_contact})"
        headers: IdentityHeaders = {"User-Agent": user_agent}
        if self.app_token:
            headers["X-RB-App-Token"] = self.app_token.get_secret_value()
        return headers

    @property
    def url_api(self) -> URL:
        """RepeaterBook API base URL."""
        return self.base_url / "api"

    @property
    def url_export_north_america(self) -> URL:
        """North-america export URL."""
        return self.url_api / "export.php"

    @property
    def url_export_rest_of_world(self) -> URL:
        """Rest of world (not north-america) export URL."""
        return self.url_api / "exportROW.php"

    # North America countries served by export.php endpoint. ClassVar so it
    # stays a constant rather than becoming a per-instance attrs field, and so
    # callers can read it off the class without building a client.
    NA_COUNTRIES: ClassVar[frozenset[str]] = frozenset(
        {
            "United States",
            "Canada",
            "Mexico",
        }
    )

    def urls_export(
        self,
        query: ExportQuery,
    ) -> set[URL]:
        """Generate export URLs for given query.

        Smart routing logic:
        - If NA-specific fields are used (state_id, county, emcomm, stype),
          only query the NA endpoint
        - If ROW-specific fields are used (region), only query the ROW endpoint
        - If countries are specified, route based on whether they're NA or ROW
        - If no routing hints, query both endpoints
        """
        mode_map: dict[Mode, ModeJSON] = {
            Mode.ANALOG: "analog",
            Mode.DMR: "DMR",
            Mode.NXDN: "NXDN",
            Mode.P25: "P25",
            Mode.TETRA: "tetra",
        }
        emergency_map: dict[Emergency, EmergencyJSON] = {
            Emergency.ARES: "ARES",
            Emergency.RACES: "RACES",
            Emergency.SKYWARN: "SKYWARN",
            Emergency.CANWARN: "CANWARN",
        }
        type_map: dict[ServiceType, ServiceTypeJSON] = {
            ServiceType.GMRS: "GMRS",
        }

        # Determine which endpoints to query based on the query parameters
        has_na_specific = bool(
            query.state_ids
            or query.counties
            or query.emergency_services
            or query.service_types
        )
        has_row_specific = bool(query.regions)

        # Check if countries are specified and categorize them
        query_countries = {country.name for country in query.countries}
        has_na_countries = bool(query_countries & self.NA_COUNTRIES)
        has_row_countries = bool(query_countries - self.NA_COUNTRIES)

        # Determine which endpoints to query
        query_na_endpoint = True
        query_row_endpoint = True

        if has_na_specific and not has_row_specific:
            # NA-specific fields used, only query NA
            query_row_endpoint = False
        elif has_row_specific and not has_na_specific:
            # ROW-specific fields used, only query ROW
            query_na_endpoint = False
        elif query_countries:
            # Countries specified - route based on country location
            query_na_endpoint = has_na_countries
            query_row_endpoint = has_row_countries

        query_na = ExportNorthAmericaQuery(
            callsign=list(query.callsigns),
            city=list(query.cities),
            landmark=list(query.landmarks),
            country=[country.name for country in query.countries],
            frequency=[str(frequency) for frequency in query.frequencies],
            mode=[mode_map[mode] for mode in query.modes],
            state_id=list(query.state_ids),
            county=list(query.counties),
            emcomm=[emergency_map[emergency] for emergency in query.emergency_services],
            stype=[type_map[service_type] for service_type in query.service_types],
        )
        # Safe cast: dict comprehension preserves TypedDict structure, only removes
        # empty values (which are optional in ExportNorthAmericaQuery).
        query_na = cast(
            "ExportNorthAmericaQuery", {k: v for k, v in query_na.items() if v}
        )

        query_world = ExportWorldQuery(
            callsign=list(query.callsigns),
            city=list(query.cities),
            landmark=list(query.landmarks),
            country=[country.name for country in query.countries],
            frequency=[str(frequency) for frequency in query.frequencies],
            mode=[mode_map[mode] for mode in query.modes],
            region=list(query.regions),
        )
        # Safe cast: dict comprehension preserves TypedDict structure, only removes
        # empty values (which are optional in ExportWorldQuery).
        query_world = cast(
            "ExportWorldQuery", {k: v for k, v in query_world.items() if v}
        )

        # Safe casts: URL % operator expects dict[str, str], and TypedDict values
        # are all list[str] which serialize correctly for query parameters.
        urls: set[URL] = set()
        if query_na_endpoint:
            na_params = cast("dict[str, str]", query_na)
            urls.add(self.url_export_north_america % na_params)
        if query_row_endpoint:
            row_params = cast("dict[str, str]", query_world)
            urls.add(self.url_export_rest_of_world % row_params)
        return urls

    async def export_json(self, url: URL) -> ExportJSON:
        """Export data for given URL."""
        data: Any = await fetch_json(
            url,
            headers=self.headers,
            cache_dir=await self.cache_dir(),
            max_cache_age=self.max_cache_age,
        )

        if not isinstance(data, dict):
            msg = f"Expected dict response from API, got {type(data).__name__}"
            raise RepeaterBookValidationError(msg)

        data = cast("dict[str, Any]", data)

        if (
            data.get("status") == "error"
            or data.get("ok") is False
            or data.get("error_code")
        ):
            message = data.get("message")
            error_code = data.get("error_code")
            raise RepeaterBookAPIError(
                message if isinstance(message, str) else "Unknown API error",
                status_code=HTTPStatus.OK,
                error_code=error_code if isinstance(error_code, str) else None,
                url=str(url),
                body=data,
            )

        if "count" not in data or "results" not in data:
            msg = "API response missing required 'count' or 'results' field"
            raise RepeaterBookValidationError(msg)

        export = cast("ExportJSON", data)

        if export["count"] >= self.max_count:
            logger.warning(
                "Reached max count for API response. Response may have been trimmed."
            )

        if export["count"] != len(export["results"]):
            logger.warning("Mismatched count and length of results.")

        return export

    async def export_multi_json(self, urls: set[URL]) -> list[ExportJSON]:
        """Export data for given URLs."""
        tasks = [self.export_json(url) for url in urls]
        return await asyncio.gather(*tasks)

    async def download(
        self,
        query: ExportQuery,
        *,
        strict: bool = False,
        skipped: list[RepeaterBookRowError] | None = None,
    ) -> list[Repeater]:
        """Download repeaters.

        Rows that cannot be modelled are logged and skipped, so a single
        malformed record does not discard an otherwise good response. The
        RepeaterBook data is community-maintained and such rows do occur.

        Args:
            query: The export query to download.
            strict: When True, raise `RepeaterBookRowError` on the first
                unmodellable row instead of skipping it.
            skipped: Optional list to collect a `RepeaterBookRowError` per
                skipped row.

        Returns:
            The downloaded repeaters, minus any skipped rows.

        Raises:
            RepeaterBookRowError: If `strict` is True and a row cannot be
                converted.
        """
        data = await self.export_multi_json(self.urls_export(query))

        results: list[RepeaterJSON] = []
        for export in data:
            results.extend(export["results"])

        repeaters = json_to_models(results, strict=strict, skipped=skipped)

        logger.info(f"Downloaded {len(repeaters)} of {len(results)} repeaters.")
        return repeaters
