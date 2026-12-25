"""Professional Dolibarr API client with comprehensive CRUD operations."""

# pylint: disable=duplicate-code,bare-except,broad-exception-caught,logging-fstring-interpolation,no-member,raise-missing-from,redefined-builtin,too-many-arguments,too-many-branches,too-many-instance-attributes,too-many-lines,too-many-locals,too-many-positional-arguments,too-many-public-methods,too-many-statements,unused-import

# pylint: disable=duplicate-code,bare-except,broad-exception-caught,logging-fstring-interpolation,no-member,raise-missing-from,redefined-builtin,too-many-arguments,too-many-branches,too-many-instance-attributes,too-many-lines,too-many-locals,too-many-positional-arguments,too-many-public-methods,too-many-statements,unused-import

import asyncio
import json
import logging
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple, Union, cast
from urllib.parse import quote
from uuid import uuid4

import aiohttp
from aiohttp import ClientSession, ClientTimeout

from .config import Config
from .throttle import api_throttle, current_tool_name, current_user_key


class DolibarrAPIError(Exception):
    """Custom exception for Dolibarr API errors."""

    def __init__(self, message: str, status_code: Optional[int] = None, response_data: Optional[Dict] = None):  # noqa: B042
        self.message = message
        self.status_code = status_code
        self.response_data = response_data
        super().__init__(self.message)


class DolibarrValidationError(DolibarrAPIError):
    """Raised for validation failures (client-side pre-checks or HTTP 400 from Dolibarr)."""


# Shared escaping helper for sqlfilters values (FR-15.9): ONE implementation, used by
# the client and imported by the server. LIKE wildcard substitution, NOT literal
# escaping: a literal apostrophe never matches inside a quoted sqlfilters value (and
# would close the quoted string), and Dolibarr's parser forbids parentheses inside
# criterion values (HTTP 400 "Bad syntax of the search string"), so both are replaced
# by the LIKE single-character wildcard ``_``. ``%`` and ``_`` already present in the
# value REMAIN wildcards — this helper does not preserve literal search text.
_SQLFILTER_REPLACED_CHARS = ("'", "’", "‘", "(", ")")


def escape_sqlfilter_value(value: str) -> str:
    """Make a user value safe inside a quoted value of Dolibarr sqlfilters.

    Apostrophes (straight or typographic) and parentheses are replaced by the
    LIKE single-character wildcard ``_``. This is wildcard substitution, not
    literal escaping: ``%`` and ``_`` in the value keep their LIKE meaning.
    """
    for char in _SQLFILTER_REPLACED_CHARS:
        value = value.replace(char, "_")
    return value


def _row_int(value: Any) -> int:
    """Int-cast a row field value, defaulting to 0 for None or non-numeric values."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


# FR-17.6: elementtype aliases upstream only maps on the GET endpoints (not on
# POST/PUT/DELETE), so every definition tool normalizes them client-side.
_EXTRAFIELD_ELEMENTTYPE_ALIASES = {"thirdparty": "societe", "contact": "socpeople"}


def _normalize_extrafield_elementtype(elementtype: str) -> str:
    """Normalize elementtype aliases: thirdparty→societe, contact→socpeople; else passthrough."""
    return _EXTRAFIELD_ELEMENTTYPE_ALIASES.get(elementtype, elementtype)


# FR-17.8: curated object_type -> REST route map for the extrafield values tools.
_OBJECT_EXTRAFIELD_ROUTES = {
    "thirdparty": "thirdparties",
    "contact": "contacts",
    "product": "products",
    "project": "projects",
    "invoice": "invoices",
    "order": "orders",
    "proposal": "proposals",
    "member": "members",
    "ticket": "tickets",
    "supplier_invoice": "supplierinvoices",
    "supplier_order": "supplierorders",
    "contract": "contracts",
    "shipment": "shipments",
    "intervention": "interventions",
}

# FR-17.4: the exact keys upstream PUT reads directly; a partial body NULLs the
# unmentioned ones, so update_extrafield always PUTs the full merged record.
_EXTRAFIELD_PUT_KEYS = (
    "label",
    "type",
    "pos",
    "size",
    "unique",
    "required",
    "default",
    "param",
    "alwayseditable",
    "perms",
    "list",
    "help",
    "computed",
    "langfile",
    "totalizable",
    "printable",
)


class DolibarrClient:
    """Professional Dolibarr API client with comprehensive functionality."""

    def __init__(self, config: Config):
        """Initialize the Dolibarr client."""
        self.config = config
        self.base_url = config.dolibarr_url.rstrip("/")
        self.api_key = config.api_key
        self.session: Optional[ClientSession] = None
        self.logger = logging.getLogger(__name__)
        self.debug_mode = getattr(config, "debug_mode", False)
        self.allow_ref_autogen = getattr(config, "allow_ref_autogen", False)
        self.ref_autogen_prefix = getattr(config, "ref_autogen_prefix", "AUTO")
        self.max_retries = getattr(config, "max_retries", 2)
        self.retry_backoff_seconds = getattr(config, "retry_backoff_seconds", 0.5)
        # FR-14: shared throttle cap (module-level singleton; clients are per-call).
        api_throttle.configure(getattr(config, "mcp_api_max_concurrent", 50))

        # Configure timeout
        self.timeout = ClientTimeout(total=30, connect=10)
        self.logger.setLevel(config.log_level)

    async def __aenter__(self):
        """Async context manager entry."""
        await self.start_session()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        """Async context manager exit."""
        await self.close_session()

    async def start_session(self):
        """Start the HTTP session."""
        if not self.session:
            self.session = aiohttp.ClientSession(
                timeout=self.timeout,
                headers={"DOLAPIKEY": self.api_key, "Content-Type": "application/json", "Accept": "application/json"},
            )

    async def close_session(self):
        """Close the HTTP session."""
        if self.session:
            await self.session.close()
            self.session = None

    @staticmethod
    def _extract_identifier(response: Any) -> Any:
        """Return the identifier from Dolibarr responses when available."""
        if isinstance(response, dict):
            if "id" in response:
                return response["id"]
            success = response.get("success")
            if isinstance(success, dict) and "id" in success:
                return success["id"]
        return response

    @staticmethod
    def _merge_payload(data: Optional[Dict[str, Any]] = None, **kwargs) -> Dict[str, Any]:
        """Merge an optional dictionary with keyword overrides."""
        payload: Dict[str, Any] = {}
        if data:
            payload.update(data)
        if kwargs:
            payload.update(kwargs)
        return payload

    async def request(
        self, method: str, endpoint: str, params: Optional[Dict] = None, data: Optional[Dict] = None
    ) -> Dict[str, Any]:
        """Public helper retained for compatibility with legacy integrations and tests."""
        return await self._make_request(method, endpoint, params=params, data=data)

    def _build_url(self, endpoint: str) -> str:
        """Build full API URL."""
        endpoint = endpoint.lstrip("/")
        base = self.base_url.rstrip("/")
        return f"{base}/{endpoint}"

    def _mask_api_key(self) -> str:
        """Return a masked representation of the API key for logging."""
        if not self.api_key:
            return "<not-set>"
        if len(self.api_key) <= 6:
            return "*" * len(self.api_key)
        return f"{self.api_key[:2]}***{self.api_key[-2:]}"

    @staticmethod
    def _now_iso() -> str:
        """Return current UTC timestamp in ISO format with Z suffix."""
        return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")

    @staticmethod
    def _generate_correlation_id() -> str:
        """Create a unique correlation identifier."""
        return str(uuid4())

    def _generate_reference(self) -> str:
        """Generate a unique reference using prefix, timestamp, and a UUID suffix."""
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
        suffix = uuid4().hex[:8]
        return f"{self.ref_autogen_prefix}_{timestamp}_{suffix}"

    def _build_validation_error(
        self,
        endpoint: str,
        missing_fields: Optional[List[str]] = None,
        invalid_fields: Optional[List[Dict[str, str]]] = None,
        message: str = "Validation failed",
        status: int = 400,
    ) -> Dict[str, Any]:
        """Build a structured validation error response."""
        return {
            "error": "Bad Request",
            "status": status,
            "message": message,
            "missing_fields": missing_fields or [],
            "invalid_fields": invalid_fields or [],
            "endpoint": f"/{endpoint.lstrip('/')}",
            "timestamp": self._now_iso(),
        }

    @staticmethod
    def _upstream_message(response_data: Any) -> Optional[str]:
        """Extract Dolibarr's error text (flat or RestException-shaped)."""
        if not isinstance(response_data, dict):
            return None
        error = response_data.get("error")
        if isinstance(error, dict) and error.get("message"):
            return str(error["message"])
        if isinstance(error, str) and error:
            return error
        if response_data.get("message"):
            return str(response_data["message"])
        if response_data.get("raw_response"):
            return str(response_data["raw_response"])[:500]
        return None

    def _build_http_error(
        self,
        endpoint: str,
        status: int,
        reason: Optional[str],
        response_data: Any,
        correlation_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Build an error payload that keeps Dolibarr's raw error JSON verbatim.

        Dolibarr answers errors as ``{"error": {"code": ..., "message": ...}, "debug": {...}}``;
        those keys are preserved untouched so the caller sees the server's own
        status/code/message/details. The wrapper adds ``status``, ``message``,
        ``correlation_id``, ``endpoint`` and ``timestamp`` on top.
        """
        payload: Dict[str, Any] = dict(response_data) if isinstance(response_data, dict) else {"raw_response": response_data}
        upstream = self._upstream_message(response_data)
        if not payload.get("message"):
            payload["message"] = upstream or f"HTTP {status}: {reason}"
        error = payload.get("error")
        if isinstance(error, dict) and error.get("code") is not None and "code" not in payload:
            payload["code"] = error["code"]
        payload["status"] = status
        payload["correlation_id"] = correlation_id or self._generate_correlation_id()
        payload["endpoint"] = f"/{endpoint.lstrip('/')}"
        payload["timestamp"] = self._now_iso()
        return payload

    def _build_internal_error(self, endpoint: str, message: str, correlation_id: str) -> Dict[str, Any]:
        """Build a structured internal server error response."""
        return {
            "error": "Internal Server Error",
            "status": 500,
            "message": message,
            "correlation_id": correlation_id,
            "endpoint": f"/{endpoint.lstrip('/')}",
            "timestamp": self._now_iso(),
        }

    @staticmethod
    def _parse_dolibarr_error_fields(message: str) -> Tuple[List[str], List[Dict[str, str]]]:
        """Derive missing/invalid fields from the real Dolibarr message.

        Splits on the markers emitted by Dolibarr validation:
        "X field missing", "X must be keyed by ...", "Payment error",
        "Add payment to bank error". No field name is ever guessed.
        """
        if not message:
            return [], []
        missing = re.findall(r"([A-Za-z_][A-Za-z0-9_]*)\s+field\s+missing", message)
        invalid: List[Dict[str, str]] = []
        keyed = re.search(r"([A-Za-z_][A-Za-z0-9_]*)\s+must\s+be\s+keyed\s+by", message)
        if keyed:
            invalid.append({"field": keyed.group(1), "message": message})
        if "Payment error" in message:
            invalid.append({"field": "payment", "message": message})
        if "Add payment to bank error" in message:
            invalid.append({"field": "bank_payment", "message": message})
        return missing, invalid

    def _build_api_error(
        self,
        endpoint: str,
        status: int,
        reason: str,
        response_text: str,
        response_data: Any,
    ) -> Dict[str, Any]:
        """Build an error payload that preserves the original Dolibarr response verbatim.

        The Dolibarr body (error.code / error.message at minimum) is returned as-is;
        the exact received text is always attached. missing_fields / invalid_fields
        are filled from the real Dolibarr message, never from a generic text.
        """
        if isinstance(response_data, dict):
            error_data = dict(response_data)
        else:
            error_data = {"raw_response": response_text}

        dolibarr_message = self._upstream_message(response_data) or ""
        if dolibarr_message:
            error_data["message"] = dolibarr_message
        elif "message" not in error_data:
            error_data["message"] = f"HTTP {status}: {reason}"

        # Always attach the exact text received from Dolibarr.
        error_data["dolibarr_raw_response"] = response_text
        error_data["status"] = status
        error_data["endpoint"] = f"/{endpoint.lstrip('/')}"
        error_data["timestamp"] = self._now_iso()

        missing, invalid = self._parse_dolibarr_error_fields(dolibarr_message)
        if not error_data.get("missing_fields"):
            error_data["missing_fields"] = missing
        if not error_data.get("invalid_fields"):
            error_data["invalid_fields"] = invalid

        if status >= 500:
            error_data["correlation_id"] = self._generate_correlation_id()

        return error_data

    def _apply_aliases(self, payload: Dict[str, Any], aliases: Dict[str, List[str]]) -> None:
        """Promote alias fields to canonical names."""
        for target, options in aliases.items():
            if target not in payload:
                for alias in options:
                    if alias in payload and payload[alias] not in (None, ""):
                        payload[target] = payload.pop(alias)
                        break

    def _validate_payload(
        self,
        endpoint: str,
        payload: Dict[str, Any],
        required_fields: List[str],
        aliases: Optional[Dict[str, List[str]]] = None,
        numeric_positive: Optional[List[str]] = None,
        enum_fields: Optional[Dict[str, List[Any]]] = None,
        required_any_of: Optional[List[List[str]]] = None,
        non_empty_fields: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """Validate payload before sending to Dolibarr and optionally auto-generate refs."""
        aliases = aliases or {}
        numeric_positive = numeric_positive or []
        enum_fields = enum_fields or {}
        required_any_of = required_any_of or []
        non_empty_fields = non_empty_fields or []

        self._apply_aliases(payload, aliases)

        missing_fields = [field for field in required_fields if field not in payload or payload[field] in (None, "")]

        invalid_fields: List[Dict[str, str]] = []

        for group in required_any_of:
            if all(payload.get(field) in (None, "") for field in group):
                missing_fields.append(" or ".join(group))

        for field in non_empty_fields:
            if field in payload and payload[field] in (None, "") and field not in missing_fields:
                missing_fields.append(field)

        for field in numeric_positive:
            if field in payload and isinstance(payload[field], (int, float)) and payload[field] < 0:
                invalid_fields.append({"field": field, "message": "must be a positive number"})

        for field, values in enum_fields.items():
            if field in payload and payload[field] not in values:
                invalid_fields.append({"field": field, "message": f"must be one of {values}"})

        if "ref" in missing_fields and self.allow_ref_autogen:
            payload["ref"] = self._generate_reference()
            missing_fields = [f for f in missing_fields if f != "ref"]

        if missing_fields or invalid_fields:
            details: List[str] = []
            if missing_fields:
                details.append(f"missing: {', '.join(missing_fields)}")
            if invalid_fields:
                details.append("invalid: " + ", ".join(f["field"] for f in invalid_fields))  # noqa: W503
            message = "Validation failed" + (f" ({'; '.join(details)})" if details else "")
            error_data = self._build_validation_error(
                endpoint=endpoint,
                missing_fields=missing_fields,
                invalid_fields=invalid_fields,
                message=message,
            )
            raise DolibarrValidationError(
                message=error_data["message"],
                status_code=error_data["status"],
                response_data=error_data,
            )

        return payload

    async def _make_request(
        self, method: str, endpoint: str, params: Optional[Dict] = None, data: Optional[Dict] = None
    ) -> Dict[str, Any]:
        """Make HTTP request to Dolibarr API."""
        if not self.session:
            await self.start_session()
        session = cast(ClientSession, self.session)

        url = self._build_url(endpoint)

        last_exception: Optional[Exception] = None

        # FR-14: every HTTP attempt passes through the shared fair wait-queue;
        # a slot is held only during the attempt itself (not during backoff).
        user_key = current_user_key()
        tool_name = current_tool_name.get() or "unknown"

        for attempt in range(self.max_retries + 1):
            slot_held = False
            try:
                await api_throttle.acquire(user_key, tool_name)
                slot_held = True
                if self.debug_mode:
                    self.logger.debug(
                        "Making %s request to %s with params=%s payload_keys=%s api_key=%s",
                        method,
                        url,
                        params or {},
                        list((data or {}).keys()),
                        self._mask_api_key(),
                    )

                kwargs: Dict[str, Any] = {
                    "params": params or {},
                }

                if data and method.upper() in ["POST", "PUT"]:
                    kwargs["json"] = data

                async with session.request(method, url, **kwargs) as response:
                    response_text = await response.text()

                    # Log response for debugging without leaking secrets
                    if self.debug_mode:
                        self.logger.debug("Response status: %s", response.status)
                        self.logger.debug("Response body (truncated): %s", response_text[:500])

                    # Try to parse JSON response
                    try:
                        response_data = json.loads(response_text) if response_text else {}
                    except json.JSONDecodeError:
                        response_data = {"raw_response": response_text}

                    # Handle error responses: for every HTTP status >= 400, keep
                    # Dolibarr's raw error JSON (status, code, message, details)
                    # verbatim and add correlation_id/endpoint on top, so the
                    # caller always sees the server's own cause. The exact
                    # received text is always attached as dolibarr_raw_response.
                    if response.status >= 400:
                        correlation_id = self._generate_correlation_id()
                        error_data = self._build_http_error(
                            endpoint=endpoint,
                            status=response.status,
                            reason=response.reason,
                            response_data=response_data,
                            correlation_id=correlation_id,
                        )
                        error_data["dolibarr_raw_response"] = response_text

                        if response.status == 400:
                            # Keep the normalized wrapper fields when Dolibarr sent
                            # them; otherwise derive them from the real Dolibarr
                            # message, plus the legacy "ref" heuristic.
                            missing: List[str] = []
                            invalid: List[Dict[str, str]] = []
                            if isinstance(response_data, dict):
                                if "missing_fields" in response_data:
                                    missing = response_data.get("missing_fields") or []
                                if "invalid_fields" in response_data:
                                    invalid = response_data.get("invalid_fields") or []
                            if not missing and not invalid:
                                message = str(error_data.get("message") or "")
                                missing, invalid = self._parse_dolibarr_error_fields(message)
                                if not missing and "ref" in message.lower():
                                    missing.append("ref")
                            error_data["missing_fields"] = missing
                            error_data["invalid_fields"] = invalid
                            self.logger.error(
                                "Bad request for %s (correlation_id=%s): %s",
                                endpoint,
                                correlation_id,
                                response_text[:500],
                            )
                            raise DolibarrValidationError(
                                message=error_data["message"],
                                status_code=response.status,
                                response_data=error_data,
                            )

                        if response.status >= 500:
                            self.logger.error(
                                "Server error %s for %s (correlation_id=%s): %s",
                                response.status,
                                endpoint,
                                error_data.get("correlation_id"),
                                response_text[:500],
                            )

                        raise DolibarrAPIError(
                            message=error_data["message"],
                            status_code=response.status,
                            response_data=error_data,
                        )

                    return response_data

            except aiohttp.ClientError as e:
                if slot_held:
                    # Released before the fallback GET and the backoff sleep.
                    api_throttle.release()
                    slot_held = False
                last_exception = e
                if endpoint == "status" and not url.endswith("/api/status"):
                    try:
                        await api_throttle.acquire(user_key, tool_name)
                        slot_held = True
                        alt_url = f"{self.base_url}/setup/modules"
                        self.logger.debug("Status failed, trying alternative: %s", alt_url)

                        async with session.get(alt_url) as response:
                            if response.status == 200:
                                return {"success": 1, "dolibarr_version": "API Available", "api_version": "1.0"}
                    except Exception as alt_exc:  # pylint: disable=broad-except
                        last_exception = alt_exc
                    finally:
                        if slot_held:
                            api_throttle.release()
                            slot_held = False

                if (
                    attempt < self.max_retries
                    and isinstance(e, aiohttp.ClientResponseError)  # noqa: W503
                    and getattr(e, "status", None) in {502, 503, 504}  # noqa: W503
                ):
                    backoff = self.retry_backoff_seconds * (2**attempt)
                    await asyncio.sleep(backoff)
                    continue
                break
            except DolibarrAPIError:
                raise
            except Exception as e:  # pylint: disable=broad-except
                last_exception = e
                break
            finally:
                if slot_held:
                    api_throttle.release()

        if isinstance(last_exception, DolibarrAPIError):
            raise last_exception

        if isinstance(last_exception, Exception):
            correlation_id = self._generate_correlation_id()
            internal_error = self._build_internal_error(
                endpoint=endpoint,
                message=str(last_exception),
                correlation_id=correlation_id,
            )
            self.logger.error(
                "Unexpected error during %s %s (correlation_id=%s): %s",
                method,
                endpoint,
                correlation_id,
                last_exception,
            )
            raise DolibarrAPIError(
                message=internal_error["message"],
                status_code=500,
                response_data=internal_error,
            ) from last_exception

        raise DolibarrAPIError(f"HTTP client error: {endpoint}")

    # ============================================================================
    # SYSTEM ENDPOINTS
    # ============================================================================

    async def test_connection(self) -> Dict[str, Any]:
        """Compatibility helper that proxies to get_status."""
        return await self.get_status()

    async def get_status(self) -> Dict[str, Any]:
        """Get API status and version information."""
        try:
            # First try the standard status endpoint
            return await self.request("GET", "status")
        except DolibarrAPIError:
            # If status fails, try to get module list as a connectivity test
            try:
                result = await self.request("GET", "setup/modules")
                if result:
                    return {
                        "success": 1,
                        "dolibarr_version": "Connected",
                        "api_version": "1.0",
                        "modules_available": isinstance(result, (list, dict)),
                    }
            except Exception:
                pass

            # If all else fails, try a simple user list
            try:
                result = await self.request("GET", "users?limit=1")
                if result is not None:
                    return {"success": 1, "dolibarr_version": "API Working", "api_version": "1.0"}
            except Exception as exc:
                raise DolibarrAPIError("Cannot connect to Dolibarr API. Please check your configuration.") from exc

    # ============================================================================
    # SETUP DICTIONARIES
    # ============================================================================

    #: Dictionaries exposed by ``GET /setup/dictionary/{name}`` whose codes
    #: (e.g. ``VIR``, ``AC_TEL``) write operations must resolve to ids.
    KNOWN_DICTIONARIES = ("payment_types", "event_types")

    async def get_dictionary(self, name: str) -> List[Dict[str, Any]]:
        """Get a setup dictionary such as ``payment_types`` or ``event_types``.

        Returns one row per entry with its instance-specific numeric ``id``,
        its stable ``code`` and its ``label``. The ids are assigned by the
        instance, not by Dolibarr defaults, so write tools must resolve codes
        through this dictionary instead of hardcoding ids.
        """
        if not name or not re.fullmatch(r"[a-z][a-z0-9_]*", name):
            error_data = self._build_validation_error(
                endpoint=f"setup/dictionary/{name}",
                invalid_fields=[{"field": "name", "message": f"invalid dictionary name '{name}'"}],
                message=f"Invalid dictionary name '{name}'",
            )
            raise DolibarrValidationError(
                message=error_data["message"],
                status_code=error_data["status"],
                response_data=error_data,
            )
        try:
            result = await self.request("GET", f"setup/dictionary/{quote(name)}")
        except DolibarrAPIError as exc:
            if exc.status_code == 404:
                error_data = self._build_validation_error(
                    endpoint=f"setup/dictionary/{name}",
                    invalid_fields=[{"field": "name", "message": f"unknown dictionary '{name}'"}],
                    message=f"Unknown dictionary '{name}'. Known dictionaries: {', '.join(self.KNOWN_DICTIONARIES)}",
                    status=404,
                )
                raise DolibarrValidationError(
                    message=error_data["message"],
                    status_code=404,
                    response_data=error_data,
                ) from exc
            raise
        rows: List[Dict[str, Any]] = result if isinstance(result, list) else []
        return [self._normalize_dictionary_row(row) for row in rows if isinstance(row, dict)]

    @staticmethod
    def _normalize_dictionary_row(row: Dict[str, Any]) -> Dict[str, Any]:
        """Normalize a dictionary row so ``id`` is numeric (Dolibarr sends it as a string)."""
        normalized = dict(row)
        raw_id = row.get("id")
        if raw_id is not None:
            try:
                normalized["id"] = int(raw_id)
            except (TypeError, ValueError):
                pass
        return normalized

    # ============================================================================
    # USER MANAGEMENT
    # ============================================================================

    async def _get_list(self, endpoint: str, params: Dict[str, Any]) -> List[Dict[str, Any]]:
        """GET a list endpoint; Dolibarr answers 404 when the (filtered) list is empty."""
        try:
            result = await self.request("GET", endpoint, params=params)
        except DolibarrAPIError as exc:
            if exc.status_code == 404:
                return []
            raise
        return result if isinstance(result, list) else []

    @staticmethod
    def _apply_page(params: Dict[str, Any], page: Optional[int]) -> None:
        """Translate a 1-based tool page into Dolibarr's 0-based ``page`` parameter.

        Dolibarr list endpoints number pages from 0: sending ``page=1`` returns
        the second page, so a first-page request must send ``page=0`` (or omit it).
        """
        if page and page > 1:
            params["page"] = page - 1

    @staticmethod
    def _validate_list_window(limit: int, page: int) -> None:
        """Enforce the bounded window of the category-aware list paths (FR-15.4).

        ``1 <= limit <= 200`` and ``page >= 1``; ``limit=0`` (which upstream reads
        as "no LIMIT clause") is rejected on these paths.
        """
        if not 1 <= int(limit) <= 200:
            raise ValueError(f"limit must be between 1 and 200 (got {limit!r})")
        if int(page) < 1:
            raise ValueError(f"page must be >= 1 (got {page!r})")

    # ========================================================================
    # FR-16: thirdparty category filtering (upstream mode=0 + category join is
    # broken on Dolibarr 21.0.0/24.0.4/24.0.5: it cross-joins BOTH category
    # tables, so an empty supplier table 404s and a non-empty one multiplies
    # rows). mode=0 + category_id is therefore resolved CLIENT-SIDE as an exact
    # membership union over both category tables; modes 1..4 stay native.
    # ========================================================================

    THIRD_PARTY_MODES = (0, 1, 2, 3, 4)
    # Slim properties fetched when local filters/sorts need row data (FR-16 R2).
    UNION_SLIM_PROPERTIES = "id,name,client,town"
    # Max IDs per upstream rowid-chain fetch (matches the 1..200 limit window).
    UNION_CHUNK_SIZE = 200

    @staticmethod
    def _validate_mode(mode: Any) -> int:
        """Validate a thirdparty list ``mode`` (FR-16 R5): an int in 0..4."""
        try:
            value = int(mode)
        except (TypeError, ValueError):
            raise ValueError(f"Invalid mode: {mode!r} (expected an int in 0..4)") from None
        if (isinstance(mode, float) and mode != value) or value not in DolibarrClient.THIRD_PARTY_MODES:
            raise ValueError(f"Invalid mode: {mode!r} (expected an int in 0..4)")
        return value

    async def _get_category_member_ids(self, category_id: int) -> List[int]:
        """Read the exact member IDs of a category from BOTH thirdparty category tables.

        RAW GETs (NOT ``_get_list``): a 404 (unknown category) must propagate as
        ``DolibarrAPIError``, never become []. Union + dedupe, sorted numerically
        (default sort: rowid ascending). WARNING: upstream transfers every
        matching ID — ``onlyids=1`` exposes no limit/offset.
        """
        member_ids: set[int] = set()
        for obj_type in ("customer", "supplier"):
            result = await self.request(
                "GET",
                f"categories/{int(category_id)}/objects",
                params={"type": obj_type, "onlyids": 1},
            )
            if not isinstance(result, list):
                continue
            for item in result:
                raw = item.get("id") if isinstance(item, dict) else item  # tolerate servers ignoring onlyids
                try:
                    member_ids.add(int(raw))
                except (TypeError, ValueError):
                    continue
        return sorted(member_ids)

    @staticmethod
    def _rowid_chain(ids: List[int], extra_sqlfilters: Optional[str] = None) -> str:
        """Build the rowid OR-chain sqlfilters, optionally ANDed with extra conditions.

        Same pattern as the existing ``ids`` param of ``get_customers``:
        ``"((t.rowid:=:i) OR (t.rowid:=:j))"``; with ``extra_sqlfilters``:
        ``"((t.rowid:=:...)) AND (<extra>)"`` (FR-16 R6).
        """
        chain = "(" + " OR ".join(f"(t.rowid:=:{int(i)})" for i in ids) + ")"
        if extra_sqlfilters:
            return f"{chain} AND ({extra_sqlfilters})"
        return chain

    async def _fetch_thirdparties_by_ids(
        self, ids: List[int], extra_sqlfilters: Optional[str] = None, properties: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """Fetch rows for exact rowids with ONE ``GET /thirdparties`` call (FR-16 R2).

        ``limit=len(ids)``, ``page=0``, ``sortfield=t.rowid``, ``sortorder=ASC``.
        ``_get_list`` is used (404→[] acceptable: rows may vanish between reads).
        """
        if not ids:
            return []
        params: Dict[str, Any] = {
            "sqlfilters": self._rowid_chain(ids, extra_sqlfilters),
            "limit": len(ids),
            "page": 0,
            "sortfield": "t.rowid",
            "sortorder": "ASC",
        }
        if properties:
            params["properties"] = properties
        return await self._get_list("thirdparties", params)

    @staticmethod
    def _reorder_rows(rows: List[Dict[str, Any]], ids: List[int]) -> List[Dict[str, Any]]:
        """Reorder fetched rows to match the requested ID order (rows may vanish)."""
        by_id: Dict[int, Dict[str, Any]] = {}
        for row in rows:
            raw = row.get("id") if isinstance(row, dict) else None
            if raw is None:
                continue
            try:
                by_id[int(raw)] = row
            except (TypeError, ValueError):
                continue
        return [by_id[i] for i in ids if i in by_id]

    async def _get_thirdparties_category_union(
        self,
        category_id: int,
        limit: int,
        page: int,
        extra_sqlfilters: Optional[str] = None,
        client: Optional[int] = None,
        town_contains: Optional[str] = None,
        ids: Optional[List[int]] = None,
        sort_by: Optional[str] = None,
        sort_order: Optional[str] = None,
        fields: Optional[List[str]] = None,
        include_total: bool = False,
    ) -> Union[List[Dict[str, Any]], Dict[str, Any]]:
        """Exact category membership union over BOTH thirdparty category tables (FR-16 R2).

        Replaces the broken upstream mode=0+category join: member IDs are read
        from ``categories/{id}/objects`` (customer + supplier, ``onlyids=1``, raw
        GETs — an unknown category 404 propagates), unioned, deduped and sorted
        by rowid; the MCP ``page`` slices that ID list and the page's rows are
        fetched with ONE rowid-chain ``GET /thirdparties`` call, then reordered
        locally. ``extra_sqlfilters`` is ANDed into every upstream row fetch
        (search variants, R6) and also forces the slim full scan, so the page
        slice is taken from the FILTERED rows (otherwise matches beyond the
        first ``limit`` member IDs would be missed). Local filters apply BEFORE
        slicing: ``client`` (exact match on row ``client``), ``town_contains``
        (case-insensitive substring on ``town``) and ``ids`` (ID-set intersect,
        no fetch) — these need row data, so ALL member rows are slim-fetched in
        chunks of ``UNION_CHUNK_SIZE`` IDs (``properties=id,name,client,town``),
        like the ``sort_by=name|client`` local sort (stable, tie-break by id;
        ``sort_order=desc`` reverses). ``include_total`` returns
        ``{"total", "page", "limit", "items"}`` with ``total`` = candidate count
        after the local filters; ``town_contains`` + ``include_total`` is
        refused (total unknown without a full scan).
        """
        if town_contains is not None and include_total:
            raise ValueError("town_contains cannot be combined with include_total: the total is unknown without a full scan")
        member_ids = await self._get_category_member_ids(category_id)
        if ids is not None:
            keep = {int(i) for i in ids}
            member_ids = [i for i in member_ids if i in keep]

        needs_rows = (
            client is not None or town_contains is not None or sort_by in ("name", "client") or extra_sqlfilters is not None
        )
        slice_start = (page - 1) * limit
        slice_stop = slice_start + limit
        if needs_rows:
            rows: List[Dict[str, Any]] = []
            for chunk_start in range(0, len(member_ids), self.UNION_CHUNK_SIZE):
                chunk_stop = chunk_start + self.UNION_CHUNK_SIZE
                chunk = member_ids[chunk_start:chunk_stop]
                rows.extend(await self._fetch_thirdparties_by_ids(chunk, extra_sqlfilters, properties=self.UNION_SLIM_PROPERTIES))
            if client is not None:
                rows = [row for row in rows if _row_int(row.get("client")) == int(client)]
            if town_contains is not None:
                needle = town_contains.lower()
                rows = [row for row in rows if needle in str(row.get("town", "")).lower()]
            if sort_by == "name":
                rows.sort(key=lambda row: (str(row.get("name") or "").lower(), _row_int(row.get("id"))))
            elif sort_by == "client":
                rows.sort(key=lambda row: (_row_int(row.get("client")), _row_int(row.get("id"))))
            else:
                rows.sort(key=lambda row: _row_int(row.get("id")))
            if sort_order == "desc":
                rows.reverse()
            total = len(rows)
            page_ids = [_row_int(row.get("id")) for row in rows[slice_start:slice_stop]]
        else:
            total = len(member_ids)
            ordered = list(member_ids)
            if sort_order == "desc":
                ordered.reverse()
            page_ids = ordered[slice_start:slice_stop]

        items = self._reorder_rows(await self._fetch_thirdparties_by_ids(page_ids, extra_sqlfilters), page_ids)
        if fields:
            items = [{key: row[key] for key in fields if key in row} for row in items]
        if include_total:
            return {"total": total, "page": int(page), "limit": int(limit), "items": items}
        return items

    async def _assert_category_exists(self, category_id: int) -> None:
        """R3 existence guard: raise a clear error when a category ID is unknown.

        ``/thirdparties`` answers 404 both for an unknown category and for an
        empty result, so an empty native category read is disambiguated with a
        raw ``GET /categories/{id}`` (404 → clear "unknown category" error).
        """
        try:
            await self.request("GET", f"categories/{int(category_id)}")
        except DolibarrAPIError as exc:
            if exc.status_code == 404:
                raise DolibarrAPIError(
                    f"Unknown category_id {int(category_id)}: no such category in Dolibarr", status_code=404
                ) from exc
            raise

    async def _get_thirdparties_native(
        self,
        params: Dict[str, Any],
        page: int,
        category_id: Optional[int],
        include_total: bool = False,
    ) -> Union[List[Dict[str, Any]], Dict[str, Any]]:
        """Native ``GET /thirdparties`` page fetch (FR-16 R3/R4): modes 1..4 with
        ``category``, or any mode 0..4 without ``category_id`` (no category join
        upstream, so mode=0 is safe there). Never sends mode=0 together with
        ``category`` (R1 — callers route that case to the union helper).

        ``include_total`` adds ``pagination_data=1`` and unwraps the upstream
        ``{"data": [...], "pagination": {...}}`` response (total from
        ``pagination.total``). On an EMPTY result (404) with ``category_id``
        set, the R3 existence guard disambiguates unknown category (clear
        error) from a legitimately empty result ([]).
        """
        if include_total:
            params["pagination_data"] = 1
        self._apply_page(params, page)
        try:
            result = await self.request("GET", "thirdparties", params=params)
        except DolibarrAPIError as exc:
            if exc.status_code != 404:
                raise
            if category_id is not None:
                await self._assert_category_exists(category_id)
            if include_total:
                return {"total": 0, "page": int(page), "limit": int(params.get("limit", 0)), "items": []}
            return []
        if not include_total:
            return result if isinstance(result, list) else []
        if isinstance(result, dict) and isinstance(result.get("data"), list):
            pagination = result.get("pagination")
            raw_total = pagination.get("total") if isinstance(pagination, dict) else None
            total = int(raw_total) if raw_total is not None else len(result["data"])
            return {"total": total, "page": int(page), "limit": int(params.get("limit", 0)), "items": result["data"]}
        rows: List[Dict[str, Any]] = result if isinstance(result, list) else []
        return {"total": len(rows), "page": int(page), "limit": int(params.get("limit", 0)), "items": rows}

    async def get_users(self, limit: int = 100, page: int = 1) -> List[Dict[str, Any]]:
        """Get list of users (``page`` starts at 1)."""
        params: Dict[str, Any] = {"limit": limit}
        self._apply_page(params, page)

        result = await self.request("GET", "users", params=params)
        return result if isinstance(result, list) else []

    async def get_user_by_id(self, user_id: int) -> Dict[str, Any]:
        """Get specific user by ID."""
        return await self.request("GET", f"users/{user_id}")

    async def get_user_rights(self, user_id: Optional[int] = None) -> Dict[str, Any]:
        """Get user rights/permissions for diagnosing 403 errors.

        When ``user_id`` is None, queries ``users/info`` (the authenticated API user).
        Otherwise, queries ``users/{user_id}``. Both include permissions via
        ``includepermissions=1``.
        """
        params = {"includepermissions": 1}
        if user_id is None:
            return await self.request("GET", "users/info", params=params)
        return await self.request("GET", f"users/{user_id}", params=params)

    async def create_user(
        self,
        data: Optional[Dict[str, Any]] = None,
        **kwargs,
    ) -> Dict[str, Any]:
        """Create a new user."""
        payload = self._merge_payload(data, **kwargs)
        result = await self.request("POST", "users", data=payload)
        return self._extract_identifier(result)

    async def update_user(
        self,
        user_id: int,
        data: Optional[Dict[str, Any]] = None,
        **kwargs,
    ) -> Dict[str, Any]:
        """Update an existing user."""
        payload = self._merge_payload(data, **kwargs)
        return await self.request("PUT", f"users/{user_id}", data=payload)

    async def delete_user(self, user_id: int) -> Dict[str, Any]:
        """Delete a user."""
        return await self.request("DELETE", f"users/{user_id}")

    # ============================================================================
    # CUSTOMER/THIRD PARTY MANAGEMENT
    # ============================================================================

    async def search_customers(
        self, sqlfilters: str, limit: int = 20, category_id: Optional[int] = None, mode: int = 0
    ) -> List[Dict[str, Any]]:
        """Search customers using SQL filters (FR-16 R6).

        ``category_id`` + ``mode`` 1..4 → native upstream ``category``+``mode``
        (ANDed with ``sqlfilters``). ``category_id`` + ``mode=0`` → client-side
        exact membership union (the upstream mode=0 category join is broken),
        with ``sqlfilters`` ANDed into every upstream row fetch. Without
        ``category_id`` the ``mode`` passes through natively (mode=0 without a
        category is safe upstream: no join, no status filter).
        """
        self._validate_list_window(limit, 1)
        mode = self._validate_mode(mode)
        if category_id is not None and mode == 0:
            # include_total is never set here, so the union helper returns a bare list.
            return cast(
                List[Dict[str, Any]],
                await self._get_thirdparties_category_union(category_id, limit, 1, extra_sqlfilters=sqlfilters),
            )
        params: Dict[str, Any] = {"limit": limit, "sqlfilters": sqlfilters, "mode": mode}
        if category_id is not None:
            params["category"] = int(category_id)
        return await self._get_list("thirdparties", params)

    async def search_thirdparties(
        self, sqlfilters: str, limit: int = 20, category_id: Optional[int] = None, mode: int = 0
    ) -> List[Dict[str, Any]]:
        """Search third parties (customers, suppliers, or both) using SQL filters.

        Same ``category_id``/``mode`` routing as ``search_customers`` (FR-16 R6).
        """
        self._validate_list_window(limit, 1)
        mode = self._validate_mode(mode)
        if category_id is not None and mode == 0:
            return cast(
                List[Dict[str, Any]],
                await self._get_thirdparties_category_union(category_id, limit, 1, extra_sqlfilters=sqlfilters),
            )
        params: Dict[str, Any] = {"limit": limit, "sqlfilters": sqlfilters, "mode": mode}
        if category_id is not None:
            params["category"] = int(category_id)
        return await self._get_list("thirdparties", params)

    # Allowlist of thirdparty fields that ``get_customers(fields=...)`` may project.
    CUSTOMER_LIST_FIELDS = (
        "id",
        "ref",
        "name",
        "address",
        "zip",
        "town",
        "client",
        "status",
        "email",
        "phone",
        "code_client",
        "idprof1",
        "idprof2",
    )
    # Sortable list fields mapped to their llx_societe column.
    CUSTOMER_SORT_FIELDS = {"id": "t.rowid", "name": "t.nom", "client": "t.client"}
    # Max upstream pages scanned when a local filter (town_contains) is active.
    LOCAL_FILTER_MAX_PAGES = 50

    async def get_customers(
        self,
        limit: int = 100,
        page: int = 1,
        client: Optional[int] = None,
        idprof2_empty: Optional[bool] = None,
        sort_by: Optional[str] = None,
        sort_order: Optional[str] = None,
        fields: Optional[List[str]] = None,
        town_contains: Optional[str] = None,
        ids: Optional[List[int]] = None,
        category_id: Optional[int] = None,
        mode: int = 0,
        include_total: bool = False,
    ) -> Union[List[Dict[str, Any]], Dict[str, Any]]:
        """Get list of customers/third parties (``page`` starts at 1).

        ``client`` optionally filters on the thirdparty type (``llx_societe.client``:
        0=Other, 1=Customer, 2=Prospect, 3=Customer+Prospect). ``idprof2_empty``
        keeps only rows whose SIRET (``t.siret`` — the DB column behind the idprof2
        API property) is NULL or ''. ``sort_by`` is one
        of ``id``/``name``/``client``; ``fields`` projects each row locally onto the
        ``CUSTOMER_LIST_FIELDS`` allowlist. ``town_contains`` filters on the town
        LOCALLY (case-insensitive substring) — it is the only way to find literal
        special characters ('(', '%', quotes) that SQL LIKE cannot match — and
        paginates internally until ``limit`` matches are found (``page`` ignored,
        at most ``LOCAL_FILTER_MAX_PAGES`` upstream pages scanned); it cannot be
        combined with ``include_total`` (total unknown without a full scan).
        ``ids`` restricts the list to the given rowids in ONE call (sqlfilters on
        ``t.rowid``) — re-read a known batch instead of one get_customer_by_id
        per record. ``category_id`` + ``mode`` route the read (FR-16):

        - ``mode=0`` + ``category_id``: client-side EXACT membership union over
          both thirdparty category tables (the native upstream mode=0 category
          join is broken on Dolibarr 21/24 — never sent upstream). ``client``,
          ``town_contains`` and ``ids`` apply locally before slicing; ``sort_by``
          name/client sorts locally; ``idprof2_empty`` is ANDed into the upstream
          row fetches.
        - ``mode`` 1..4 + ``category_id``: native upstream ``category``+``mode``
          (1=current customers, 2=prospects, 3=neither — customer category table;
          4=suppliers — supplier category table). An empty result disambiguates
          unknown category (clear error) from a legitimately empty one.
        - without ``category_id``: native passthrough for all modes 0..4.

        ``include_total=True`` returns ``{"total", "page", "limit", "items"}``
        instead of a bare list (native paths read the upstream ``pagination``
        block; the union path counts the candidate IDs after local filters).
        """
        self._validate_list_window(limit, page)
        mode = self._validate_mode(mode)
        if town_contains is not None and include_total:
            raise ValueError("town_contains cannot be combined with include_total: the total is unknown without a full scan")
        if fields:
            unknown = [f for f in fields if f not in self.CUSTOMER_LIST_FIELDS]
            if unknown:
                raise ValueError(f"Unknown fields: {unknown} (allowlist: {list(self.CUSTOMER_LIST_FIELDS)})")
        if sort_by is not None and sort_by not in self.CUSTOMER_SORT_FIELDS:
            raise ValueError(f"Invalid sort_by: {sort_by!r} (expected one of {sorted(self.CUSTOMER_SORT_FIELDS)})")

        if category_id is not None and mode == 0:
            # FR-16 R1/R2: never send mode=0 + category upstream (broken join).
            extra_sqlfilters = "((t.siret:is:null) OR (t.siret:=:''))" if idprof2_empty else None
            return await self._get_thirdparties_category_union(
                category_id,
                limit,
                page,
                extra_sqlfilters=extra_sqlfilters,
                client=client,
                town_contains=town_contains,
                ids=ids,
                sort_by=sort_by,
                sort_order=sort_order,
                fields=fields,
                include_total=include_total,
            )

        params: Dict[str, Any] = {"limit": limit, "mode": mode}
        if category_id is not None:
            params["category"] = int(category_id)
        filters = []
        if client is not None:
            filters.append(f"(t.client:=:{int(client)})")
        if idprof2_empty:
            filters.append("((t.siret:is:null) OR (t.siret:=:''))")
        if ids is not None:
            if not ids:
                if include_total:
                    return {"total": 0, "page": int(page), "limit": int(limit), "items": []}
                return []
            rowids = [int(i) for i in ids]  # int() coerces: values can never inject SQL
            filters.append("(" + " OR ".join(f"(t.rowid:=:{i})" for i in rowids) + ")")
            params["limit"] = max(int(limit), len(rowids))
        if filters:
            params["sqlfilters"] = " AND ".join(filters)
        if sort_by is not None:
            params["sortfield"] = self.CUSTOMER_SORT_FIELDS[sort_by]
            params["sortorder"] = "DESC" if sort_order == "desc" else "ASC"

        if town_contains is None:
            result = await self._get_thirdparties_native(params, page, category_id, include_total)
            if fields:
                if isinstance(result, dict):
                    result["items"] = [{key: row[key] for key in fields if key in row} for row in result["items"]]
                else:
                    result = [{key: row[key] for key in fields if key in row} for row in result]
            return result
        rows = await self._get_customers_town_contains(params, limit, town_contains)
        if fields:
            rows = [{key: row[key] for key in fields if key in row} for row in rows]
        return rows

    async def _get_customers_town_contains(
        self, base_params: Dict[str, Any], limit: int, town_contains: str
    ) -> List[Dict[str, Any]]:
        """Collect rows whose town contains ``town_contains`` (local, case-insensitive).

        Dolibarr's sqlfilters LIKE cannot match literal '(' or '%' (and rejects a
        parenthesis in a value with HTTP 400), so this filter runs locally while the
        upstream list is paginated automatically (0-based pages, 404 = no more rows).
        """
        needle = town_contains.lower()
        per_page = max(int(limit), 100)
        matches: List[Dict[str, Any]] = []
        for page_idx in range(self.LOCAL_FILTER_MAX_PAGES):
            if len(matches) >= limit:
                break
            params = dict(base_params)
            params["limit"] = per_page
            params["page"] = page_idx
            try:
                batch = await self.request("GET", "thirdparties", params=params)
            except DolibarrAPIError as exc:
                if exc.status_code == 404:
                    break  # Dolibarr answers 404 when a (filtered) list is empty
                raise
            if not isinstance(batch, list) or not batch:
                break
            matches.extend(row for row in batch if needle in str(row.get("town", "")).lower())
            if len(batch) < per_page:
                break  # last upstream page
        return matches[:limit]

    async def get_suppliers(
        self, limit: int = 100, page: int = 1, category_id: Optional[int] = None, include_total: bool = False
    ) -> Union[List[Dict[str, Any]], Dict[str, Any]]:
        """Get list of suppliers (``page`` starts at 1).

        ``GET /thirdparties`` with ``mode=4`` FIXED (current suppliers,
        ``t.fournisseur = 1``) — native passthrough (FR-16 R7): with
        ``category_id`` the category is matched in the supplier category table
        (``llx_categorie_fournisseur``) only, and an empty result disambiguates
        unknown category (clear error) from a legitimately empty one.
        ``include_total=True`` returns ``{"total", "page", "limit", "items"}``
        (upstream ``pagination_data`` block).
        """
        self._validate_list_window(limit, page)
        params: Dict[str, Any] = {"limit": int(limit), "mode": 4}
        if category_id is not None:
            params["category"] = int(category_id)
        return await self._get_thirdparties_native(params, page, category_id, include_total)

    async def get_customer_by_id(self, customer_id: int) -> Dict[str, Any]:
        """Get specific customer by ID."""
        return await self.request("GET", f"thirdparties/{customer_id}")

    async def create_customer(
        self,
        data: Optional[Dict[str, Any]] = None,
        **kwargs,
    ) -> Dict[str, Any]:
        """Create a new customer/third party."""
        payload = self._merge_payload(data, **kwargs)

        type_value = payload.pop("type", None)
        if type_value is not None:
            payload.setdefault("client", 1 if type_value in (1, 3) else 0)
            payload.setdefault("fournisseur", 1 if type_value in (2, 3) else 0)
        else:
            payload.setdefault("client", 1)

        payload.setdefault("status", payload.get("status", 1))
        payload.setdefault("country_id", payload.get("country_id", 1))

        # With numbering modules (e.g. "elephant": CU2026-0001 / SU2026-0001)
        # Dolibarr requires the customer/supplier code and only generates it
        # when asked with "-1"; without it the creation fails with a 500.
        if payload.get("client") in (1, 3, "1", "3"):
            payload.setdefault("code_client", "-1")
        if payload.get("fournisseur") in (1, "1"):
            payload.setdefault("code_fournisseur", "-1")

        result = await self.request("POST", "thirdparties", data=payload)
        return self._extract_identifier(result)

    async def update_customer(
        self,
        customer_id: int,
        data: Optional[Dict[str, Any]] = None,
        **kwargs,
    ) -> Dict[str, Any]:
        """Update an existing customer."""
        payload = self._merge_payload(data, **kwargs)

        type_value = payload.pop("type", None)
        if type_value is not None:
            payload["client"] = 1 if type_value in (1, 3) else 0
            payload["fournisseur"] = 1 if type_value in (2, 3) else 0

        return await self.request("PUT", f"thirdparties/{customer_id}", data=payload)

    async def delete_customer(self, customer_id: int) -> Dict[str, Any]:
        """Delete a customer."""
        return await self.request("DELETE", f"thirdparties/{customer_id}")

    # Fields accepted per item of ``batch_update_customers`` (same allowlist as update_customer).
    BATCH_UPDATE_FIELDS = (
        "name",
        "email",
        "phone",
        "address",
        "zip",
        "town",
        "status",
        "client",
        "idprof1",
        "idprof2",
        "idprof3",
        "idprof4",
        "idprof5",
        "idprof6",
        "note_private",
        "note_public",
    )

    async def batch_update_customers(self, items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Update several customers in one call; returns one result entry per item.

        Each item must contain ``customer_id`` plus any of the ``BATCH_UPDATE_FIELDS``
        allowlist; ALL items are validated before any HTTP call, so a bad item aborts
        the batch without side effects. A failing item does not stop the batch: its
        entry carries ``ok=False`` with the error, successful entries carry the full
        updated third party under ``result`` (verification without a second call).
        """
        allowed = ("customer_id", *self.BATCH_UPDATE_FIELDS)
        for item in items:
            if not isinstance(item, dict) or item.get("customer_id") is None:
                raise ValueError("Each batch item must be an object with a 'customer_id'")
            unknown = [key for key in item if key not in allowed]
            if unknown:
                raise ValueError(f"Unknown fields in batch item: {unknown} (allowlist: {list(allowed)})")

        results: List[Dict[str, Any]] = []
        for item in items:
            customer_id = int(item["customer_id"])
            payload = {key: value for key, value in item.items() if key != "customer_id"}
            try:
                updated = await self.update_customer(customer_id, **payload)
                results.append({"customer_id": customer_id, "ok": True, "result": updated})
            except DolibarrAPIError as exc:
                results.append(
                    {
                        "customer_id": customer_id,
                        "ok": False,
                        "error": {"message": exc.message, "status_code": exc.status_code},
                    }
                )
        return results

    async def get_categories(self, type: str = "thirdparty", limit: int = 100) -> List[Dict[str, Any]]:
        """List categories/tags, optionally restricted to one object ``type``.

        The default ``type='thirdparty'`` is an alias: Dolibarr does not accept the
        literal 'thirdparty' as a category type (unknown names map to -1 and return
        an empty list), so it queries both the ``customer`` and ``supplier`` families
        and merges the rows, capped at ``limit`` when positive (``limit <= 0`` returns
        all merged rows, matching explicit types). Explicit types are sent as-is.
        """
        if type == "thirdparty":
            rows: List[Dict[str, Any]] = []
            for family in ("customer", "supplier"):
                rows.extend(await self._get_list("categories", {"limit": limit, "type": family}))
            return rows[:limit] if limit > 0 else rows
        params: Dict[str, Any] = {"limit": limit, "type": type}
        return await self._get_list("categories", params)

    async def _resolve_category_type(self, category_id: int) -> str:
        """Resolve a category's object type to 'customer' or 'supplier'.

        GETs ``categories/{category_id}`` and maps its ``type`` field (numeric or string):
        1/'1'/'supplier' -> 'supplier', 2/'2'/'customer' -> 'customer'.
        Raises ValueError for any other category type.
        """
        category = await self.request("GET", f"categories/{int(category_id)}")
        raw_type = category.get("type") if isinstance(category, dict) else None
        if raw_type in (1, "1", "supplier"):
            return "supplier"
        if raw_type in (2, "2", "customer"):
            return "customer"
        raise ValueError(f"Category {category_id} has unsupported type {raw_type!r} (expected customer or supplier)")

    async def get_thirdparties_by_category(
        self, category_id: int, limit: int = 100, page: int = 1, mode: int = 0, include_total: bool = False
    ) -> Union[List[Dict[str, Any]], Dict[str, Any]]:
        """List ONE page of third parties linked to a category/tag (FR-16).

        ``mode=0`` (default): client-side EXACT membership union over both
        thirdparty category tables — member IDs are read from
        ``categories/{id}/objects`` (customer + supplier, ``onlyids=1``, raw
        GETs; an unknown category 404 propagates as an error, an existing but
        empty category answers []), unioned, deduped, sorted by rowid, sliced by
        ``page`` and fetched with ONE rowid-chain ``GET /thirdparties`` call.
        The native upstream mode=0+category join is broken on Dolibarr
        21.0.0/24.0.4/24.0.5 (cross-join of both category tables) and is never
        sent. WARNING: the two ID reads transfer every matching ID unbounded
        (upstream exposes no limit/offset).

        ``mode`` 1..4: native upstream ``category``+``mode`` passthrough
        (1=current customers, 2=prospects, 3=neither — customer category table;
        4=suppliers — supplier category table); an empty result disambiguates
        unknown category (clear error) from a legitimately empty one.

        ``include_total=True`` returns ``{"total", "page", "limit", "items"}``.
        """
        self._validate_list_window(limit, page)
        mode = self._validate_mode(mode)
        if mode == 0:
            return await self._get_thirdparties_category_union(category_id, limit, page, include_total=include_total)
        params: Dict[str, Any] = {"limit": int(limit), "category": int(category_id), "mode": mode}
        return await self._get_thirdparties_native(params, page, int(category_id), include_total)

    # Object types accepted by ``GET /categories/{id}/objects`` upstream
    # (categorie.class.php MAP_OBJ_CLASS: 'thirdparty' is NOT one of them —
    # thirdparty tags are the 'customer'/'supplier' families).
    CATEGORY_OBJECT_TYPES = ("customer", "supplier", "product", "contact", "project", "member", "ticket")

    async def category_has_objects(self, category_id: int, type: str) -> bool:
        """Return True when a category/tag links at least one object of ``type``.

        Existence-only wrapper around ``GET /categories/{id}/objects`` with
        ``onlyids=1``: returns a BOOLEAN, never the objects or the ID list.
        WARNING: Dolibarr still transfers every matching ID — the upstream method
        exposes no limit/offset, so prefer the related list tool with
        ``category_id``, ``limit=1``, ``page=1`` when only existence matters.
        ``type`` is the Dolibarr object type string, validated against
        ``CATEGORY_OBJECT_TYPES``. A 404 (unknown category) propagates as
        ``DolibarrAPIError``.
        """
        if type not in self.CATEGORY_OBJECT_TYPES:
            raise ValueError(f"Invalid type: {type!r} (expected one of {list(self.CATEGORY_OBJECT_TYPES)})")
        result = await self.request(
            "GET",
            f"categories/{int(category_id)}/objects",
            params={"type": type, "onlyids": 1},
        )
        return isinstance(result, list) and len(result) > 0

    async def set_thirdparty_category(self, customer_id: int, category_id: int, action: str = "add") -> Dict[str, Any]:
        """Link (``action='add'``) or unlink (``action='remove'``) a category tag on a third party.

        Resolves the category's object type (customer or supplier) then uses
        ``POST|DELETE /categories/{category_id}/objects/{customer|supplier}/{thirdparty_id}``.
        """
        if action not in ("add", "remove"):
            raise ValueError(f"Invalid action: {action!r} (expected add or remove)")
        resolved_type = await self._resolve_category_type(category_id)
        method = "POST" if action == "add" else "DELETE"
        return await self.request(method, f"categories/{int(category_id)}/objects/{resolved_type}/{int(customer_id)}")

    # ============================================================================
    # PRODUCT MANAGEMENT
    # ============================================================================

    async def search_products(self, sqlfilters: str, limit: int = 20, category_id: Optional[int] = None) -> List[Dict[str, Any]]:
        """Search products using SQL filters.

        ``category_id`` maps to the upstream ``category`` parameter (native tag
        filter, ANDed with ``sqlfilters`` upstream).
        """
        self._validate_list_window(limit, 1)
        params: Dict[str, Any] = {"limit": limit, "sqlfilters": sqlfilters}
        if category_id is not None:
            params["category"] = int(category_id)
        return await self._get_list("products", params)

    async def get_products(self, limit: int = 100, page: int = 1, category_id: Optional[int] = None) -> List[Dict[str, Any]]:
        """Get list of products (``page`` starts at 1).

        ``category_id`` maps to the upstream ``category`` parameter (native
        product tag filter, ``llx_categorie_product``).
        """
        self._validate_list_window(limit, page)
        params: Dict[str, Any] = {"limit": int(limit)}
        self._apply_page(params, page)
        if category_id is not None:
            params["category"] = int(category_id)
        return await self._get_list("products", params)

    async def get_product_by_id(self, product_id: int) -> Dict[str, Any]:
        """Get specific product by ID."""
        return await self.request("GET", f"products/{product_id}")

    async def create_product(
        self,
        data: Optional[Dict[str, Any]] = None,
        **kwargs,
    ) -> Dict[str, Any]:
        """Create a new product or service."""
        payload = self._merge_payload(data, **kwargs)
        payload = self._validate_payload(
            endpoint="products",
            payload=payload,
            required_fields=["ref", "label", "type"],
            aliases={"label": ["name"]},
            numeric_positive=["price", "price_ttc"],
            enum_fields={"type": ["product", "service", 0, 1]},
            required_any_of=[["price", "price_ttc"]],
            non_empty_fields=["price", "price_ttc", "tva_tx"],
        )
        result = await self.request("POST", "products", data=payload)
        return self._extract_identifier(result)

    async def update_product(
        self,
        product_id: int,
        data: Optional[Dict[str, Any]] = None,
        **kwargs,
    ) -> Dict[str, Any]:
        """Update an existing product."""
        payload = self._merge_payload(data, **kwargs)
        return await self.request("PUT", f"products/{product_id}", data=payload)

    async def delete_product(self, product_id: int) -> Dict[str, Any]:
        """Delete a product."""
        return await self.request("DELETE", f"products/{product_id}")

    # ============================================================================
    # INVOICE MANAGEMENT
    # ============================================================================

    async def get_invoices(
        self,
        limit: int = 100,
        status: Optional[str] = None,
        customer_id: Optional[int] = None,
        page: int = 0,
        sortfield: Optional[str] = None,
        sortorder: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Get list of invoices.

        ``page`` is zero-based, as in the Dolibarr REST API. ``customer_id``
        maps to Dolibarr's ``thirdparty_ids`` filter.
        """
        params: Dict[str, Any] = {"limit": limit}
        if status:
            params["status"] = status
        if customer_id is not None:
            params["thirdparty_ids"] = str(customer_id)
        if page:
            params["page"] = page
        if sortfield:
            params["sortfield"] = sortfield
        if sortorder:
            params["sortorder"] = sortorder

        try:
            result = await self.request("GET", "invoices", params=params)
        except DolibarrAPIError as exc:
            # Dolibarr answers 404 when the filtered list is empty.
            if exc.status_code == 404:
                return []
            raise
        return result if isinstance(result, list) else []

    async def get_invoice_by_id(self, invoice_id: int) -> Dict[str, Any]:
        """Get specific invoice by ID including invoice lines.

        Note: Dolibarr API separates invoice header and lines into different endpoints.
        This method combines both to provide complete invoice data including lines.
        """
        invoice = await self.request("GET", f"invoices/{invoice_id}")

        # Fetch invoice lines separately (Dolibarr API design)
        try:
            lines = await self.request("GET", f"invoices/{invoice_id}/lines")
            invoice["lines"] = lines if isinstance(lines, list) else []
        except DolibarrAPIError as e:
            # If lines endpoint fails, return invoice without lines
            # This ensures backward compatibility with older Dolibarr versions
            self.logger.warning("Failed to fetch lines for invoice %s: %s", invoice_id, str(e))
            invoice["lines"] = []

        return invoice

    @staticmethod
    def _map_line_vat(line: Dict[str, Any]) -> None:
        """Map the tool-level ``vat`` field to Dolibarr's ``tva_tx``.

        Dolibarr ignores an unknown ``vat`` key and silently books the line
        at 0% VAT, so the rate must travel as ``tva_tx``.
        """
        if "vat" in line:
            vat = line.pop("vat")
            line.setdefault("tva_tx", vat)

    async def create_invoice(
        self,
        data: Optional[Dict[str, Any]] = None,
        **kwargs,
    ) -> Dict[str, Any]:
        """Create a new invoice."""
        payload = self._merge_payload(data, **kwargs)

        # Fix: Map customer_id to socid
        if "customer_id" in payload and "socid" not in payload:
            payload["socid"] = payload.pop("customer_id")

        # Fix: Map product_id to fk_product in lines
        if "lines" in payload and isinstance(payload["lines"], list):
            for line in payload["lines"]:
                if "product_id" in line:
                    line["fk_product"] = line.pop("product_id")
                self._map_line_vat(line)
                # Ensure product_type is passed if present (0=Product, 1=Service)
                if "product_type" in line:
                    line["product_type"] = line["product_type"]

        payload = self._validate_payload(
            endpoint="invoices",
            payload=payload,
            required_fields=["socid"],
        )

        result = await self.request("POST", "invoices", data=payload)
        return self._extract_identifier(result)

    async def update_invoice(
        self,
        invoice_id: int,
        data: Optional[Dict[str, Any]] = None,
        **kwargs,
    ) -> Dict[str, Any]:
        """Update an existing invoice."""
        payload = self._merge_payload(data, **kwargs)
        return await self.request("PUT", f"invoices/{invoice_id}", data=payload)

    async def delete_invoice(self, invoice_id: int) -> Dict[str, Any]:
        """Delete an invoice."""
        return await self.request("DELETE", f"invoices/{invoice_id}")

    async def add_invoice_line(
        self,
        invoice_id: int,
        data: Optional[Dict[str, Any]] = None,
        **kwargs,
    ) -> Dict[str, Any]:
        """Add a line to an invoice."""
        payload = self._merge_payload(data, **kwargs)

        # Map product_id to fk_product if present
        if "product_id" in payload:
            payload["fk_product"] = payload.pop("product_id")
        self._map_line_vat(payload)

        existing_ids = await self._invoice_line_ids(invoice_id)
        try:
            return await self.request("POST", f"invoices/{invoice_id}/lines", data=payload)
        except DolibarrAPIError as exc:
            if not exc.status_code or exc.status_code < 500 or existing_ids is None:
                raise
            # Dolibarr sometimes answers 5xx although the line was inserted.
            # Report the created line instead of an error so callers don't
            # retry and duplicate it.
            created = (await self._invoice_line_ids(invoice_id) or set()) - existing_ids
            if len(created) != 1:
                raise
            line_id = created.pop()
            self.logger.warning(
                "Dolibarr returned HTTP %s for invoices/%s/lines but line %s was created",
                exc.status_code,
                invoice_id,
                line_id,
            )
            return line_id

    async def _invoice_line_ids(self, invoice_id: int) -> Optional[set]:
        """Return the ids of an invoice's lines, or None if they can't be read."""
        try:
            lines = await self.request("GET", f"invoices/{invoice_id}/lines")
        except DolibarrAPIError:
            return None
        if not isinstance(lines, list):
            return None
        return {int(line.get("id") or line.get("rowid")) for line in lines}

    async def update_invoice_line(
        self,
        invoice_id: int,
        line_id: int,
        data: Optional[Dict[str, Any]] = None,
        **kwargs,
    ) -> Dict[str, Any]:
        """Update a line in an invoice.

        Dolibarr's PUT on an invoice line resets every field that is not sent
        (qty, price, description... fall back to 0/empty), so the current line
        is read first and the requested changes are merged into it.
        """
        changes = self._merge_payload(data, **kwargs)
        self._map_line_vat(changes)

        lines = await self.request("GET", f"invoices/{invoice_id}/lines")
        lines_list: List[Dict[str, Any]] = lines if isinstance(lines, list) else []
        current = next(
            (line for line in lines_list if str(line.get("id") or line.get("rowid")) == str(line_id)),
            None,
        )
        if current is None:
            raise DolibarrAPIError(
                message=f"Line {line_id} not found on invoice {invoice_id}",
                status_code=404,
            )

        payload = {field: current.get(field) for field in self._INVOICE_LINE_FIELDS if current.get(field) not in (None, "")}
        if "desc" not in payload and current.get("description"):
            payload["desc"] = current["description"]
        payload.update(changes)
        return await self.request("PUT", f"invoices/{invoice_id}/lines/{line_id}", data=payload)

    # Line fields Dolibarr rewrites on PUT invoices/{id}/lines/{lineid}.
    _INVOICE_LINE_FIELDS = (
        "desc",
        "subprice",
        "qty",
        "tva_tx",
        "localtax1_tx",
        "localtax2_tx",
        "fk_product",
        "product_type",
        "remise_percent",
        "info_bits",
        "special_code",
        "fk_parent_line",
        "label",
        "fk_unit",
        "pa_ht",
        "fk_fournprice",
        "date_start",
        "date_end",
        "situation_percent",
        "multicurrency_subprice",
        "vat_src_code",
        "rang",
        "array_options",
    )

    async def delete_invoice_line(self, invoice_id: int, line_id: int) -> Dict[str, Any]:
        """Delete a line from an invoice."""
        return await self.request("DELETE", f"invoices/{invoice_id}/lines/{line_id}")

    async def validate_invoice(self, invoice_id: int, warehouse_id: int = 0, not_trigger: int = 0) -> Dict[str, Any]:
        """Validate an invoice."""
        payload = {"idwarehouse": warehouse_id, "not_trigger": not_trigger}
        return await self.request("POST", f"invoices/{invoice_id}/validate", data=payload)

    # ============================================================================
    # SUPPLIER INVOICE MANAGEMENT
    # ============================================================================

    # Line fields the supplier-invoice API honors. ``desc``/``subprice`` are
    # silently ignored there (line created with empty description, price 0).
    _SUPPLIER_LINE_FIELDS = (
        "description",
        "pu_ht",
        "qty",
        "tva_tx",
        "localtax1_tx",
        "localtax2_tx",
        "fk_product",
        "product_type",
    )
    _SUPPLIER_LINE_FORBIDDEN = ("desc", "subprice")

    @staticmethod
    def _date_to_epoch(value: Any) -> Any:
        """Convert a YYYY-MM-DD date to a local-midnight timestamp (Dolibarr stores dates that way)."""
        if value in (None, "") or isinstance(value, (int, float)):
            return value
        return int(datetime.strptime(str(value), "%Y-%m-%d").timestamp())

    @staticmethod
    def _date_to_epoch_utc(value: Any) -> Any:
        """Convert a YYYY-MM-DD date to a midnight-UTC timestamp.

        Instance convention for date columns (llx_bank.datev included): a
        local-midnight timestamp is truncated to the previous day by the
        server's date column, so date strings travel as midnight UTC.
        """
        if value in (None, "") or isinstance(value, (int, float)):
            return value
        return int(datetime.strptime(str(value), "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp())

    @staticmethod
    def _to_date_str(value: Any) -> str:
        """Normalize a filter bound to a YYYY-MM-DD string (llx_bank date columns are DATE type).

        Timestamps are converted as UTC dates. Anything else must already be
        a YYYY-MM-DD string, otherwise the value is rejected (it would be
        interpolated into a sqlfilters string).
        """
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return datetime.fromtimestamp(int(value), timezone.utc).date().isoformat()
        text = str(value)
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
            raise DolibarrValidationError(f"Invalid date {value!r}: expected YYYY-MM-DD or a Unix timestamp", status_code=400)
        return text

    @staticmethod
    def _to_int(value: Any) -> Optional[int]:
        """Best-effort int conversion (Dolibarr sends ids/flags as strings)."""
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    def _check_supplier_line_payload(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Reject fields Dolibarr would silently drop and normalize the rest."""
        forbidden = [field for field in self._SUPPLIER_LINE_FORBIDDEN if field in payload]
        if forbidden:
            raise DolibarrValidationError(
                f"Fields {forbidden} are not supported on supplier invoice lines: Dolibarr silently ignores "
                "them (empty description, price 0). Use 'description' and 'pu_ht' instead.",
                status_code=400,
            )
        if "product_id" in payload:
            payload["fk_product"] = payload.pop("product_id")
        payload.setdefault("localtax1_tx", 0)
        payload.setdefault("localtax2_tx", 0)
        return payload

    async def list_unpaid_invoices(
        self,
        direction: str = "both",
        socid: Optional[int] = None,
        date_from: Optional[str] = None,
        date_to: Optional[str] = None,
        paid: Optional[bool] = None,
        limit: int = 100,
        page: int = 0,
    ) -> Dict[str, List[Dict[str, Any]]]:
        """List customer and/or supplier invoices with typed filters (FR-12.1).

        No raw sqlfilters: date range and socid are translated server-side into
        single-condition sqlfilters per endpoint. Returns
        ``{"customer": [...], "supplier": [...]}``.
        """
        if direction not in ("customer", "supplier", "both"):
            raise DolibarrValidationError(
                f"direction must be 'customer', 'supplier' or 'both', got {direction!r}", status_code=400
            )

        def _build_filters(endpoint_prefix: str) -> Optional[str]:
            """Build a single-condition sqlfilter. Dolibarr rejects combined conditions."""
            conditions: List[str] = []
            if paid is False:
                conditions.append("(t.paye:=:0)")
            elif paid is True:
                conditions.append("(t.paye:=:1)")
            if socid is not None:
                conditions.append(f"({endpoint_prefix}.fk_soc:=:{int(socid)})")
            if date_from:
                conditions.append(f"({endpoint_prefix}.datef:>=:{date_from})")
            if date_to:
                conditions.append(f"({endpoint_prefix}.datef:<=:{date_to})")
            # Dolibarr sqlfilters accept only ONE condition per call on these endpoints.
            return conditions[0] if conditions else None

        result: Dict[str, List[Dict[str, Any]]] = {}
        if direction in ("customer", "both"):
            params: Dict[str, Any] = {"limit": limit, "page": page}
            filt = _build_filters("t")
            if filt:
                params["sqlfilters"] = filt
            try:
                rows: Any = await self.request("GET", "invoices", params=params)
            except DolibarrAPIError as exc:
                if exc.status_code == 404:
                    rows = []
                else:
                    raise
            result["customer"] = rows if isinstance(rows, list) else []
        if direction in ("supplier", "both"):
            params = {"limit": limit, "page": page}
            filt = _build_filters("t")
            if filt:
                params["sqlfilters"] = filt
            try:
                rows = await self.request("GET", "supplierinvoices", params=params)
            except DolibarrAPIError as exc:
                if exc.status_code == 404:
                    rows = []
                else:
                    raise
            result["supplier"] = rows if isinstance(rows, list) else []
        return result

    async def get_supplier_invoices(
        self,
        limit: int = 100,
        sqlfilters: Optional[str] = None,
        page: int = 0,
        sortfield: Optional[str] = None,
        sortorder: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """List supplier invoices.

        ``sqlfilters`` must be a single ``t.``-prefixed condition (e.g.
        ``(t.fk_soc:=:3)``); combined conditions return 0 rows in Dolibarr.
        ``page`` is zero-based, as in the Dolibarr REST API.
        """
        params: Dict[str, Any] = {"limit": limit}
        if sqlfilters:
            params["sqlfilters"] = sqlfilters
        if page:
            params["page"] = page
        if sortfield:
            params["sortfield"] = sortfield
        if sortorder:
            params["sortorder"] = sortorder

        try:
            result = await self.request("GET", "supplierinvoices", params=params)
        except DolibarrAPIError as exc:
            # Dolibarr answers 404 when the filtered list is empty.
            if exc.status_code == 404:
                return []
            raise
        return result if isinstance(result, list) else []

    async def search_invoice_lines(
        self,
        query: str,
        invoice_type: str = "any",
        match: str = "contains",
        limit: int = 20,
        max_invoices: int = 100,
    ) -> List[Dict[str, Any]]:
        """Search invoice lines (customer and/or supplier invoices) by description text.

        Dolibarr has no global line-search endpoint, so the most recent invoices
        (up to ``max_invoices`` per type) are listed and their lines scanned.
        ``match='contains'`` is a case-insensitive substring match on the line
        description, ``match='exact'`` a case-insensitive full match. Stops as
        soon as ``limit`` matches are found.
        """
        if match not in ("contains", "exact"):
            raise DolibarrValidationError(f"match must be 'contains' or 'exact', got {match!r}", status_code=400)
        if invoice_type not in ("any", "customer", "supplier"):
            raise DolibarrValidationError(
                f"invoice_type must be 'any', 'customer' or 'supplier', got {invoice_type!r}", status_code=400
            )
        needle = query.strip().lower()
        endpoints = []
        if invoice_type in ("any", "customer"):
            endpoints.append(("invoices", "customer"))
        if invoice_type in ("any", "supplier"):
            endpoints.append(("supplierinvoices", "supplier"))

        matches: List[Dict[str, Any]] = []
        for endpoint, kind in endpoints:
            invoices = await self._get_list(endpoint, {"limit": max_invoices, "sortfield": "t.rowid", "sortorder": "DESC"})
            for inv in invoices:
                if len(matches) >= limit:
                    return matches
                try:
                    lines = await self.request("GET", f"{endpoint}/{inv.get('id')}/lines")
                except DolibarrAPIError as exc:
                    if exc.status_code == 404:
                        continue
                    raise
                line_rows: List[Dict[str, Any]] = lines if isinstance(lines, list) else []
                for line in line_rows:
                    desc = str(line.get("desc") or line.get("label") or "")
                    hay = desc.strip().lower()
                    if (match == "exact" and hay == needle) or (match == "contains" and needle in hay):
                        matches.append(
                            {
                                "invoice_id": inv.get("id"),
                                "invoice_ref": inv.get("ref"),
                                "invoice_type": kind,
                                "socid": inv.get("socid") or inv.get("fk_soc"),
                                "line_id": line.get("id"),
                                "desc": line.get("desc"),
                                "subprice": line.get("subprice"),
                                "qty": line.get("qty"),
                                "tva_tx": line.get("tva_tx"),
                                "total_ht": line.get("total_ht"),
                                "total_ttc": line.get("total_ttc"),
                                "fk_product": line.get("fk_product"),
                            }
                        )
                        if len(matches) >= limit:
                            return matches
        return matches

    async def create_supplier_invoice(
        self,
        data: Optional[Dict[str, Any]] = None,
        **kwargs,
    ) -> Dict[str, Any]:
        """Create a supplier invoice draft, then add the optional ``lines`` one by one.

        ``type=2`` creates a credit note. Returns the new invoice id.
        """
        payload = self._merge_payload(data, **kwargs)
        if "supplier_id" in payload and "socid" not in payload:
            payload["socid"] = payload.pop("supplier_id")
        if not payload.get("socid"):
            raise DolibarrValidationError("socid (supplier_id) is required", status_code=400)
        for field in ("date", "datef", "date_lim_reglement"):
            if field in payload:
                payload[field] = self._date_to_epoch(payload[field])
        if "date" in payload:
            payload.setdefault("datef", payload["date"])
        if "due_date" in payload:
            payload["date_lim_reglement"] = self._date_to_epoch(payload.pop("due_date"))

        lines = payload.pop("lines", None) or []
        result = await self.request("POST", "supplierinvoices", data=payload)
        invoice_id = self._extract_identifier(result)
        for line in lines:
            await self.add_supplier_invoice_line(invoice_id, **line)
        return invoice_id

    async def add_supplier_invoice_line(
        self,
        invoice_id: int,
        data: Optional[Dict[str, Any]] = None,
        **kwargs,
    ) -> Dict[str, Any]:
        """Add a line to a draft supplier invoice.

        Raises an explicit error when the invoice is not a draft: Dolibarr
        answers a silent no-op (response 0) when adding a line to a validated
        invoice, which must not pass unnoticed.
        """
        payload = self._check_supplier_line_payload(self._merge_payload(data, **kwargs))

        invoice = await self.request("GET", f"supplierinvoices/{invoice_id}")
        status = invoice.get("status", invoice.get("statut")) if isinstance(invoice, dict) else None
        if str(status) != "0":
            raise DolibarrAPIError(
                message=(
                    f"Cannot add a line to supplier invoice {invoice_id}: it is not a draft "
                    f"(status={status}). Use set_supplier_invoice_to_draft first."
                ),
                status_code=409,
            )

        result = await self.request("POST", f"supplierinvoices/{invoice_id}/lines", data=payload)
        if not result:
            raise DolibarrAPIError(
                message=f"Dolibarr did not create the line on supplier invoice {invoice_id} (empty response)",
                status_code=409,
            )
        return result

    async def update_supplier_invoice_line(
        self,
        invoice_id: int,
        line_id: int,
        data: Optional[Dict[str, Any]] = None,
        **kwargs,
    ) -> Dict[str, Any]:
        """Update a line of a supplier invoice.

        Dolibarr's PUT on a supplier invoice line resets every field that is
        not sent, so the current line is read first and changes are merged in.
        """
        changes = self._check_supplier_line_payload(self._merge_payload(data, **kwargs))

        lines = await self.request("GET", f"supplierinvoices/{invoice_id}/lines")
        lines_list: List[Dict[str, Any]] = lines if isinstance(lines, list) else []
        current = next(
            (line for line in lines_list if str(line.get("id") or line.get("rowid")) == str(line_id)),
            None,
        )
        if current is None:
            raise DolibarrAPIError(
                message=f"Line {line_id} not found on supplier invoice {invoice_id}",
                status_code=404,
            )

        payload = {field: current.get(field) for field in self._SUPPLIER_LINE_FIELDS if current.get(field) not in (None, "")}
        payload.update(changes)
        return await self.request("PUT", f"supplierinvoices/{invoice_id}/lines/{line_id}", data=payload)

    async def validate_supplier_invoice(self, invoice_id: int, warehouse_id: int = 0, not_trigger: int = 0) -> Dict[str, Any]:
        """Validate a draft supplier invoice; returns the final ref (``SI...`` / ``SA...``)."""
        payload = {"idwarehouse": warehouse_id, "not_trigger": not_trigger}
        return await self.request("POST", f"supplierinvoices/{invoice_id}/validate", data=payload)

    async def set_supplier_invoice_to_draft(self, invoice_id: int) -> Dict[str, Any]:
        """Set a validated supplier invoice back to draft (ref and payments kept).

        Dolibarr >= 22 exposes ``POST {id}/settodraft``; older versions answer
        404 there, so fall back to ``PUT status=0`` (same effect, ref kept).
        """
        try:
            return await self.request("POST", f"supplierinvoices/{invoice_id}/settodraft", data={})
        except DolibarrAPIError as exc:
            if exc.status_code != 404:
                raise
            return await self.request("PUT", f"supplierinvoices/{invoice_id}", data={"status": 0})

    async def set_supplier_invoice_paid(self, invoice_id: int) -> Dict[str, Any]:
        """Mark a validated supplier invoice as paid.

        Dolibarr >= 22 exposes ``POST {id}/settopaid``; older versions answer
        404 there, so fall back to ``PUT status=2, paye=1``.
        """
        try:
            return await self.request("POST", f"supplierinvoices/{invoice_id}/settopaid", data={})
        except DolibarrAPIError as exc:
            if exc.status_code != 404:
                raise
            return await self.request("PUT", f"supplierinvoices/{invoice_id}", data={"status": 2, "paye": 1})

    async def update_supplier_invoice(
        self,
        invoice_id: int,
        data: Optional[Dict[str, Any]] = None,
        **kwargs,
    ) -> Dict[str, Any]:
        """Update a supplier invoice (label, ref_supplier; idempotent on validated/paid invoices)."""
        payload = self._merge_payload(data, **kwargs)
        return await self.request("PUT", f"supplierinvoices/{invoice_id}", data=payload)

    # ============================================================================
    # SUPPLIER RECURRING INVOICE TEMPLATES (llx_facture_fourn_rec / _det_rec)
    # ============================================================================

    #: Would-be REST route, mirroring the customer templates at /invoices/templates.
    #: Stock Dolibarr (<= 24.0.4 and develop) ships no route for supplier recurring
    #: invoice templates, so these calls degrade with an actionable error until a
    #: release exposes them; no DB access is added for this.
    _SUPPLIER_TEMPLATES_ENDPOINT = "supplierinvoices/templates"

    @staticmethod
    def _is_supplier_templates_absent(exc: DolibarrAPIError) -> bool:
        """True when the answer means the templates route does not exist on this instance.

        Stock Dolibarr answers 501 "API not found" for unknown API classes, 404 for
        unknown routes — but ``supplierinvoices/templates`` falls through to the
        ``supplierinvoices/{id}`` route and answers 400 "invalid value specified for
        `id`", which counts as absent too.
        """
        if exc.status_code in (404, 501):
            return True
        return exc.status_code == 400 and "invalid value specified for `id`" in (exc.message or "")

    async def _request_supplier_templates(self, method: str, path: str = "", **kwargs) -> Any:
        """Call the templates endpoint, degrading with an actionable error when absent."""
        endpoint = self._SUPPLIER_TEMPLATES_ENDPOINT if not path else f"{self._SUPPLIER_TEMPLATES_ENDPOINT}/{path.lstrip('/')}"
        try:
            return await self.request(method, endpoint, **kwargs)
        except DolibarrAPIError as exc:
            if self._is_supplier_templates_absent(exc):
                raise DolibarrAPIError(
                    message=(
                        f"This Dolibarr instance exposes no REST endpoint for supplier recurring invoice "
                        f"templates ({endpoint} answered HTTP {exc.status_code}: {exc.message}). Manage them "
                        "in the Dolibarr UI (fourn/facture/card-rec.php) or upgrade to a Dolibarr release "
                        "that ships the endpoint; these tools start working automatically once it exists."
                    ),
                    status_code=exc.status_code,
                    response_data=exc.response_data,
                ) from exc
            raise

    async def get_supplier_invoice_templates(
        self,
        limit: int = 100,
        supplier_id: Optional[int] = None,
        page: int = 0,
    ) -> List[Dict[str, Any]]:
        """List supplier recurring invoice templates, optionally of one supplier (fk_soc)."""
        params: Dict[str, Any] = {"limit": limit}
        if supplier_id is not None:
            params["sqlfilters"] = f"(t.fk_soc:=:{int(supplier_id)})"
        if page:
            params["page"] = page
        result = await self._request_supplier_templates("GET", params=params)
        return result if isinstance(result, list) else []

    async def get_supplier_invoice_template(self, template_id: int) -> Dict[str, Any]:
        """Get one supplier recurring invoice template with its lines attached."""
        template = await self._request_supplier_templates("GET", str(template_id))
        lines = await self._request_supplier_templates("GET", f"{template_id}/lines")
        if isinstance(template, dict):
            template["lines"] = lines if isinstance(lines, list) else []
        return template

    async def update_supplier_invoice_template(
        self,
        template_id: int,
        data: Optional[Dict[str, Any]] = None,
        **kwargs,
    ) -> Dict[str, Any]:
        """Update a supplier recurring invoice template (title/label, ref_supplier)."""
        payload = self._merge_payload(data, **kwargs)
        if "label" in payload:
            payload.setdefault("title", payload.pop("label"))
        return await self._request_supplier_templates("PUT", str(template_id), data=payload)

    async def update_supplier_invoice_template_line(
        self,
        template_id: int,
        line_id: int,
        data: Optional[Dict[str, Any]] = None,
        **kwargs,
    ) -> Dict[str, Any]:
        """Update a line of a supplier recurring invoice template (pu_ht, qty).

        As on supplier invoice lines, a PUT resets every field not sent, so the
        current line is read first and changes are merged in.
        """
        changes = self._merge_payload(data, **kwargs)
        lines = await self._request_supplier_templates("GET", f"{template_id}/lines")
        lines_list: List[Dict[str, Any]] = lines if isinstance(lines, list) else []
        current = next(
            (line for line in lines_list if str(line.get("id") or line.get("rowid")) == str(line_id)),
            None,
        )
        if current is None:
            raise DolibarrAPIError(
                message=f"Line {line_id} not found on supplier invoice template {template_id}",
                status_code=404,
            )
        payload = {
            field: current.get(field)
            for field in ("description", "pu_ht", "qty", "tva_tx")
            if current.get(field) not in (None, "")
        }
        payload.update(changes)
        return await self._request_supplier_templates("PUT", f"{template_id}/lines/{line_id}", data=payload)

    # ============================================================================
    # PAYMENTS
    # ============================================================================

    async def _resolve_payment_mode_id(self, payment_mode: Any) -> int:
        """Resolve a payment mode code (e.g. ``VIR``) or numeric id to the instance's numeric id.

        Ids are assigned by the instance, so codes are resolved through the
        ``payment_types`` dictionary rather than hardcoded.
        """
        if isinstance(payment_mode, bool):
            raise DolibarrValidationError(f"Invalid payment mode {payment_mode!r}", status_code=400)
        if isinstance(payment_mode, int):
            return payment_mode
        text = str(payment_mode).strip()
        if text.isdigit():
            return int(text)
        for row in await self.get_dictionary("payment_types"):
            if str(row.get("code", "")).upper() == text.upper():
                return int(row["id"])
        raise DolibarrValidationError(
            f"Unknown payment mode '{payment_mode}': pass a numeric payment_mode_id or a code "
            "listed by get_dictionary('payment_types') (e.g. VIR, LIQ, CHQ, CB, PRE).",
            status_code=400,
        )

    def _payment_datepaye(self, payment_date: Any) -> int:
        """Payment date as integer Unix timestamp (the payments endpoints reject strings)."""
        if payment_date in (None, ""):
            return int(datetime.now().timestamp())
        return int(self._date_to_epoch(payment_date))

    @staticmethod
    def _closepaidinvoices_param(closepaidinvoices: bool) -> str:
        """The payments endpoints want the strings 'yes'/'no', never a boolean."""
        return "yes" if closepaidinvoices else "no"

    async def pay_invoice(
        self,
        invoice_id: int,
        payment_mode: Any,
        accountid: Optional[int] = None,
        direction: str = "customer",
        payment_date: Any = None,
        closepaidinvoices: bool = True,
        num_payment: Optional[str] = None,
        comment: Optional[str] = None,
        amount: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Record a payment on a CUSTOMER invoice via ``POST /invoices/{id}/payments``.

        The endpoint pays the full remaining amount (no ``amount`` parameter) and
        500s on supplier invoice ids, so the invoice is fetched first: a supplier
        invoice id is rejected with a pointer to :meth:`pay_supplier_invoice`.
        ``direction='supplier'`` delegates to :meth:`pay_supplier_invoice`.
        Returns the new payment id.
        """
        if direction == "supplier":
            if amount is None:
                raise DolibarrValidationError("amount is required when direction='supplier'", status_code=400)
            return await self.pay_supplier_invoice(
                invoice_id,
                amount=amount,
                payment_mode=payment_mode,
                accountid=accountid,
                payment_date=payment_date,
                closepaidinvoices=closepaidinvoices,
                num_payment=num_payment,
                comment=comment,
            )
        if direction != "customer":
            raise DolibarrValidationError("direction must be 'customer' or 'supplier'", status_code=400)
        try:
            await self.request("GET", f"invoices/{invoice_id}")
        except DolibarrAPIError as exc:
            if exc.status_code == 404:
                try:
                    await self.request("GET", f"supplierinvoices/{invoice_id}")
                except DolibarrAPIError as supplier_exc:
                    raise exc from supplier_exc  # not a supplier invoice either: keep the original 404
                raise DolibarrAPIError(
                    message=(
                        f"Invoice {invoice_id} is a supplier invoice: pay_invoice only records customer "
                        "payments. Use pay_supplier_invoice (or direction='supplier') instead."
                    ),
                    status_code=400,
                ) from exc
            raise
        params: Dict[str, Any] = {
            "datepaye": self._payment_datepaye(payment_date),
            "paymentid": await self._resolve_payment_mode_id(payment_mode),
            "closepaidinvoices": self._closepaidinvoices_param(closepaidinvoices),
        }
        if accountid is not None:
            params["accountid"] = int(accountid)
        if num_payment:
            params["num_payment"] = str(num_payment)
        if comment:
            params["comment"] = str(comment)
        return await self.request("POST", f"invoices/{invoice_id}/payments", params=params)

    async def pay_supplier_invoice(
        self,
        invoice_id: int,
        amount: float,
        payment_mode: Any,
        accountid: Optional[int] = None,
        payment_date: Any = None,
        closepaidinvoices: bool = True,
        num_payment: Optional[str] = None,
        comment: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Record a payment on a supplier invoice via ``POST /supplierinvoices/{id}/payments``.

        The endpoint accepts its fields only as QUERY parameters: ``datepaye`` as
        integer Unix timestamp, ``payment_mode_id`` numeric (codes resolved via
        the ``payment_types`` dictionary), ``closepaidinvoices`` as 'yes'/'no',
        plus ``accountid`` and ``amount``. Returns the new payment id.
        """
        params: Dict[str, Any] = {
            "datepaye": self._payment_datepaye(payment_date),
            "payment_mode_id": await self._resolve_payment_mode_id(payment_mode),
            "closepaidinvoices": self._closepaidinvoices_param(closepaidinvoices),
            "amount": amount,
        }
        if accountid is not None:
            params["accountid"] = int(accountid)
        if num_payment:
            params["num_payment"] = str(num_payment)
        if comment:
            params["comment"] = str(comment)
        return await self.request("POST", f"supplierinvoices/{invoice_id}/payments", params=params)

    async def get_invoice_payments(self, invoice_id: int, direction: str = "customer") -> List[Dict[str, Any]]:
        """List the payments recorded on an invoice, customer or supplier.

        Returns one entry per payment with its date, amount, mode code,
        ``num_payment`` and bank account id (resolved from the bank line).
        """
        if direction not in ("customer", "supplier"):
            raise DolibarrValidationError("direction must be 'customer' or 'supplier'", status_code=400)
        endpoint = "invoices" if direction == "customer" else "supplierinvoices"
        try:
            rows = await self.request("GET", f"{endpoint}/{invoice_id}/payments")
        except DolibarrAPIError as exc:
            if exc.status_code == 404:
                return []
            raise
        rows_list: List[Dict[str, Any]] = rows if isinstance(rows, list) else []
        line_to_account = await self._bank_line_accounts(
            {str(row.get("fk_bank_line")) for row in rows_list if row.get("fk_bank_line")}
        )
        return [
            {
                "ref": row.get("ref"),
                "date": row.get("date"),
                "amount": row.get("amount"),
                "mode": row.get("type"),
                "num_payment": row.get("num"),
                "bank_line_id": row.get("fk_bank_line"),
                "bank_account_id": line_to_account.get(str(row.get("fk_bank_line"))),
            }
            for row in rows_list
        ]

    async def _bank_line_accounts(self, line_ids: set) -> Dict[str, Any]:
        """Map bank line ids to their bank account id (best effort, bank module)."""
        remaining = {line_id for line_id in line_ids if line_id}
        resolved: Dict[str, Any] = {}
        if not remaining:
            return resolved
        try:
            accounts = await self.request("GET", "bankaccounts", params={"limit": 100})
        except DolibarrAPIError:
            return resolved
        if not isinstance(accounts, list):
            return resolved
        for account in accounts:
            if not remaining:
                break
            try:
                lines = await self.request("GET", f"bankaccounts/{account.get('id')}/lines", params={"limit": 100})
            except DolibarrAPIError:
                continue
            if not isinstance(lines, list):
                continue
            for line in lines:
                line_id = str(line.get("id"))
                if line_id in remaining:
                    resolved[line_id] = line.get("fk_account") or account.get("id")
                    remaining.discard(line_id)
        return resolved

    # ============================================================================
    # BANK MANAGEMENT (accounts, lines, line links - statement reconciliation)
    # ============================================================================

    async def get_bank_accounts(self, limit: int = 100) -> List[Dict[str, Any]]:
        """List bank accounts (``GET /bankaccounts``)."""
        return await self._get_list("bankaccounts", {"limit": limit})

    @staticmethod
    def _escape_like_value(value: str) -> str:
        """Make a user value safe inside a quoted ``like`` sqlfilters value.

        Same rule as the server's ``_escape_sqlfilter``: a literal apostrophe
        never matches (and would close the quoted string), so it is replaced
        by the LIKE single-character wildcard ``_``.
        """
        for apostrophe in ("'", "’", "‘"):
            value = value.replace(apostrophe, "_")
        return value

    @staticmethod
    def _compact_bank_line(row: Dict[str, Any]) -> Dict[str, Any]:
        """Keep only the reconciliation-relevant fields of a raw bank line (~10 KB -> ~150 B)."""
        return {
            "rowid": int(row.get("id") or row.get("rowid") or 0),
            "datev": row.get("datev"),
            "dateo": row.get("dateo"),
            "label": row.get("label"),
            "amount": float(row.get("amount") or 0),
            "num_releve": row.get("num_releve"),
            "rappro": int(row.get("rappro") or 0),
        }

    async def get_bank_lines(
        self,
        account_id: int,
        from_date: Optional[Any] = None,
        to_date: Optional[Any] = None,
        label_contains: Optional[str] = None,
        num_releve: Optional[str] = None,
        amount: Optional[float] = None,
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        """List bank lines of an account as compact rows (see :meth:`_compact_bank_line`).

        Filtering is done server-side, but this endpoint rejects the ``t.``
        prefix (5xx) and multi-condition ``sqlfilters`` (0 rows observed), so
        exactly ONE condition per call is sent, without prefix, and multiple
        filters are merged locally by rowid. ``limit`` caps the returned rows
        (the endpoint itself ignores the ``limit`` parameter). Date bounds are
        compared on datev as quoted YYYY-MM-DD strings: datev is a SQL DATE
        column, so epoch values never match it.
        """
        endpoint = f"bankaccounts/{account_id}/lines"
        conditions: List[str] = []
        if from_date not in (None, ""):
            conditions.append(f"(datev:>=:'{self._to_date_str(from_date)}')")
        if to_date not in (None, ""):
            conditions.append(f"(datev:<=:'{self._to_date_str(to_date)}')")
        if label_contains:
            conditions.append(f"(label:like:'%{self._escape_like_value(str(label_contains))}%')")
        if num_releve:
            conditions.append(f"(num_releve:like:'%{self._escape_like_value(str(num_releve))}%')")
        if amount is not None:
            conditions.append(f"(amount:=:{amount})")

        if not conditions:
            rows = await self._get_list(endpoint, {})
        else:
            merged: Optional[Dict[str, Dict[str, Any]]] = None
            for condition in conditions:
                rows = await self._get_list(endpoint, {"sqlfilters": condition})
                by_id = {str(row.get("id")): row for row in rows}
                merged = by_id if merged is None else {key: row for key, row in merged.items() if key in by_id}
            rows = list((merged or {}).values())
        return [self._compact_bank_line(row) for row in rows[:limit]]

    async def get_bank_line_links(self, account_id: int, line_ids: List[int]) -> Dict[str, List[Dict[str, Any]]]:
        """Resolve the objects linked to bank lines (``GET /bankaccounts/{id}/lines/{line_id}/links``).

        One call resolves a whole batch of line ids (each link lookup costs
        ~1s server-side). Returns ``{line_id: [links]}``; a line without links
        maps to an empty list.
        """

        async def _links(line_id: int) -> List[Dict[str, Any]]:
            try:
                links = await self.request("GET", f"bankaccounts/{account_id}/lines/{line_id}/links")
            except DolibarrAPIError as exc:
                if exc.status_code == 404:
                    return []
                raise
            return links if isinstance(links, list) else []

        resolved = await asyncio.gather(*[_links(int(line_id)) for line_id in line_ids])
        return {str(line_id): links for line_id, links in zip(line_ids, resolved)}

    async def create_bank_line(
        self,
        account_id: int,
        data: Optional[Dict[str, Any]] = None,
        **kwargs,
    ) -> Dict[str, Any]:
        """Create a manual bank line (``POST /bankaccounts/{id}/lines``); returns the new line id.

        ``date``/``datev`` accept YYYY-MM-DD or a Unix timestamp. This is the
        only place ``num_releve`` (bank statement number) can be set through
        the API. ``type`` is a payment mode code (VIR, LIQ, CHQ, CB, PRE...).
        """
        payload = self._merge_payload(data, **kwargs)
        payload = self._validate_payload(
            endpoint=f"bankaccounts/{account_id}/lines",
            payload=payload,
            required_fields=["date", "type", "label", "amount"],
        )
        for field in ("date", "datev"):
            if field in payload:
                payload[field] = self._date_to_epoch_utc(payload[field])
        payload.setdefault("datev", payload["date"])
        result = await self.request("POST", f"bankaccounts/{account_id}/lines", data=payload)
        return self._extract_identifier(result)

    # ============================================================================
    # ORDER MANAGEMENT
    # ============================================================================

    async def get_orders(self, limit: int = 100, status: Optional[str] = None, ref: Optional[str] = None) -> List[Dict[str, Any]]:
        """Get list of orders. ``ref`` filters on the order number by prefix."""
        params: Dict[str, Any] = {"limit": limit}
        if status:
            params["status"] = status
        if ref:
            params["sqlfilters"] = f"(t.ref:like:'{self._escape_like_value(ref)}%')"

        result = await self.request("GET", "orders", params=params)
        return result if isinstance(result, list) else []

    async def get_order_by_id(self, order_id: int) -> Dict[str, Any]:
        """Get specific order by ID."""
        return await self.request("GET", f"orders/{order_id}")

    async def create_order(
        self,
        data: Optional[Dict[str, Any]] = None,
        **kwargs,
    ) -> Dict[str, Any]:
        """Create a new order."""
        payload = self._merge_payload(data, **kwargs)
        result = await self.request("POST", "orders", data=payload)
        return self._extract_identifier(result)

    async def update_order(
        self,
        order_id: int,
        data: Optional[Dict[str, Any]] = None,
        **kwargs,
    ) -> Dict[str, Any]:
        """Update an existing order."""
        payload = self._merge_payload(data, **kwargs)
        return await self.request("PUT", f"orders/{order_id}", data=payload)

    async def delete_order(self, order_id: int) -> Dict[str, Any]:
        """Delete an order."""
        return await self.request("DELETE", f"orders/{order_id}")

    # ============================================================================
    # PROPOSAL (QUOTE) MANAGEMENT
    # ============================================================================

    @staticmethod
    def _date_to_timestamp(value: Any) -> Any:
        """Turn a YYYY-MM-DD date into the Unix timestamp Dolibarr stores.

        Noon UTC keeps the same calendar day whatever the server timezone.
        Other values (timestamps, empty) are passed through unchanged.
        """
        if isinstance(value, str) and len(value) == 10:
            try:
                day = datetime.strptime(value, "%Y-%m-%d").replace(hour=12, tzinfo=timezone.utc)
            except ValueError:
                return value
            return int(day.timestamp())
        return value

    async def get_proposals(
        self,
        limit: int = 20,
        customer_id: Optional[int] = None,
        status: Optional[int] = None,
        page: int = 0,
        sortfield: Optional[str] = None,
        sortorder: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Get list of commercial proposals (quotes). ``page`` is zero-based."""
        params: Dict[str, Any] = {"limit": limit}
        if customer_id is not None:
            params["thirdparty_ids"] = str(customer_id)
        if status is not None:
            params["sqlfilters"] = f"(t.fk_statut:=:{int(status)})"
        if page:
            params["page"] = page
        if sortfield:
            params["sortfield"] = sortfield
        if sortorder:
            params["sortorder"] = sortorder

        try:
            result = await self.request("GET", "proposals", params=params)
        except DolibarrAPIError as exc:
            # Dolibarr answers 404 when the filtered list is empty.
            if exc.status_code == 404:
                return []
            raise
        return result if isinstance(result, list) else []

    async def get_proposal_by_id(self, proposal_id: int) -> Dict[str, Any]:
        """Get a commercial proposal, lines included."""
        return await self.request("GET", f"proposals/{proposal_id}")

    def _prepare_proposal_payload(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        aliases = {
            "customer_id": "socid",
            "project_id": "fk_project",
            "validity_days": "duree_validite",
            "payment_terms_id": "cond_reglement_id",
            "payment_mode_id": "mode_reglement_id",
        }
        for alias, field in aliases.items():
            if alias in payload and field not in payload:
                payload[field] = payload.pop(alias)
        if "date" in payload:
            payload["date"] = self._date_to_timestamp(payload["date"])
        if "delivery_date" in payload:
            payload["delivery_date"] = self._date_to_timestamp(payload["delivery_date"])
        return payload

    async def create_proposal(
        self,
        data: Optional[Dict[str, Any]] = None,
        **kwargs,
    ) -> Dict[str, Any]:
        """Create a draft commercial proposal; returns its id."""
        payload = self._prepare_proposal_payload(self._merge_payload(data, **kwargs))
        if "date" not in payload:
            payload["date"] = int(datetime.now(timezone.utc).timestamp())
        for line in payload.get("lines") or []:
            if "product_id" in line:
                line["fk_product"] = line.pop("product_id")
            self._map_line_vat(line)
        payload = self._validate_payload(
            endpoint="proposals",
            payload=payload,
            required_fields=["socid"],
        )
        result = await self.request("POST", "proposals", data=payload)
        return self._extract_identifier(result)

    async def update_proposal(
        self,
        proposal_id: int,
        data: Optional[Dict[str, Any]] = None,
        **kwargs,
    ) -> Dict[str, Any]:
        """Update the header of a commercial proposal.

        Dolibarr recomputes the end of validity on every update from the
        default validity period, so the current period is sent back unless a
        new one is given.
        """
        payload = self._prepare_proposal_payload(self._merge_payload(data, **kwargs))
        if "duree_validite" not in payload:
            current = await self.request("GET", f"proposals/{proposal_id}")
            start = current.get("date") if isinstance(current, dict) else None
            end = current.get("fin_validite") if isinstance(current, dict) else None
            if start is not None and end is not None:
                try:
                    payload["duree_validite"] = max(0, round((int(end) - int(start)) / 86400))
                except (TypeError, ValueError):
                    pass
        return await self.request("PUT", f"proposals/{proposal_id}", data=payload)

    async def delete_proposal(self, proposal_id: int) -> Dict[str, Any]:
        """Delete a commercial proposal."""
        return await self.request("DELETE", f"proposals/{proposal_id}")

    async def add_proposal_line(
        self,
        proposal_id: int,
        data: Optional[Dict[str, Any]] = None,
        **kwargs,
    ) -> Dict[str, Any]:
        """Add a line to a draft commercial proposal; returns the line id."""
        payload = self._merge_payload(data, **kwargs)
        if "product_id" in payload:
            payload["fk_product"] = payload.pop("product_id")
        self._map_line_vat(payload)
        return await self.request("POST", f"proposals/{proposal_id}/line", data=payload)

    async def update_proposal_line(
        self,
        proposal_id: int,
        line_id: int,
        data: Optional[Dict[str, Any]] = None,
        **kwargs,
    ) -> Dict[str, Any]:
        """Update a proposal line; fields that are not given keep their values."""
        # Unlike invoices, Dolibarr's proposal PUT keeps the fields not sent.
        payload = self._merge_payload(data, **kwargs)
        self._map_line_vat(payload)
        return await self.request("PUT", f"proposals/{proposal_id}/lines/{line_id}", data=payload)

    async def delete_proposal_line(self, proposal_id: int, line_id: int) -> Dict[str, Any]:
        """Delete a line from a draft commercial proposal."""
        return await self.request("DELETE", f"proposals/{proposal_id}/lines/{line_id}")

    async def validate_proposal(self, proposal_id: int, not_trigger: int = 0) -> Dict[str, Any]:
        """Validate a draft commercial proposal (assigns its final reference)."""
        return await self.request("POST", f"proposals/{proposal_id}/validate", data={"notrigger": not_trigger})

    # ============================================================================
    # SUPPLIER PROPOSALS (PRICE REQUESTS)
    # ============================================================================

    async def get_supplier_proposals(
        self,
        limit: int = 20,
        supplier_id: Optional[int] = None,
        status: Optional[int] = None,
        page: int = 0,
        sortfield: Optional[str] = None,
        sortorder: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Get list of supplier proposals (price requests). ``page`` is zero-based.

        ``supplier_id`` travels as the ``thirdparty_ids`` query parameter (the
        index endpoint honors it); ``status`` as a single ``sqlfilters``
        condition, like every supplier endpoint.
        """
        params: Dict[str, Any] = {"limit": limit}
        if supplier_id is not None:
            params["thirdparty_ids"] = str(supplier_id)
        if status is not None:
            params["sqlfilters"] = f"(t.fk_statut:=:{int(status)})"
        if page:
            params["page"] = page
        if sortfield:
            params["sortfield"] = sortfield
        if sortorder:
            params["sortorder"] = sortorder

        try:
            result = await self.request("GET", "supplierproposals", params=params)
        except DolibarrAPIError as exc:
            # Dolibarr answers 404 when the filtered list is empty.
            if exc.status_code == 404:
                return []
            raise
        return result if isinstance(result, list) else []

    async def get_supplier_proposal_by_id(self, supplier_proposal_id: int) -> Dict[str, Any]:
        """Get one supplier proposal (price request), lines included."""
        return await self.request("GET", f"supplierproposals/{supplier_proposal_id}")

    def _prepare_supplier_proposal_payload(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        aliases = {
            "supplier_id": "socid",
            "project_id": "fk_projet",
            "payment_terms_id": "fk_cond_reglement",
            "payment_mode_id": "fk_mode_reglement",
        }
        for alias, field in aliases.items():
            if alias in payload and field not in payload:
                payload[field] = payload.pop(alias)
        if "delivery_date" in payload:
            payload["delivery_date"] = self._date_to_epoch(payload["delivery_date"])
        return payload

    async def create_supplier_proposal(
        self,
        data: Optional[Dict[str, Any]] = None,
        **kwargs,
    ) -> Dict[str, Any]:
        """Create a draft supplier proposal (price request) for a supplier.

        No lines are sent at creation: Dolibarr <= 24.0.x inserts empty lines
        when a ``lines`` array travels in the POST (fixed in develop,
        Dolibarr/dolibarr#41007, no 24.0.x backport), so any ``lines`` argument
        is dropped. Lines are added afterwards with
        ``add_supplier_proposal_line`` (Dolibarr 25+). Returns the new id
        together with the draft (PROV) reference.
        """
        payload = self._prepare_supplier_proposal_payload(self._merge_payload(data, **kwargs))
        payload.pop("lines", None)
        payload = self._validate_payload(
            endpoint="supplierproposals",
            payload=payload,
            required_fields=["socid"],
        )
        result = await self.request("POST", "supplierproposals", data=payload)
        proposal_id = self._extract_identifier(result)
        ref = None
        try:
            draft = await self.request("GET", f"supplierproposals/{proposal_id}")
            if isinstance(draft, dict):
                ref = draft.get("ref")
        except DolibarrAPIError:
            pass
        return {"id": proposal_id, "ref": ref}

    async def update_supplier_proposal(
        self,
        supplier_proposal_id: int,
        data: Optional[Dict[str, Any]] = None,
        **kwargs,
    ) -> Dict[str, Any]:
        """Update the header of a supplier proposal (price request)."""
        payload = self._prepare_supplier_proposal_payload(self._merge_payload(data, **kwargs))
        return await self.request("PUT", f"supplierproposals/{supplier_proposal_id}", data=payload)

    async def delete_supplier_proposal(self, supplier_proposal_id: int) -> Dict[str, Any]:
        """Delete a supplier proposal (price request), draft only.

        Dolibarr's REST delete has no status guard, so the client refuses a
        proposal whose status is anything but draft (0) or unreadable: price
        requests that were answered, signed or refused stay in Dolibarr.
        """
        self._require_positive_int_id("supplier_proposal_id", supplier_proposal_id, endpoint="supplierproposals")
        current = await self.request("GET", f"supplierproposals/{supplier_proposal_id}")
        status = self._to_int(current.get("status", current.get("statut")))
        if status != 0:
            message = (
                f"supplier proposal {supplier_proposal_id} is not a draft (status {status}) and cannot be "
                "deleted; only draft price requests are deleted, keep answered/signed/refused ones in Dolibarr"
            )
            raise DolibarrValidationError(
                message=message,
                status_code=409,
                response_data=self._build_validation_error(
                    endpoint=f"supplierproposals/{supplier_proposal_id}",
                    message=message,
                    status=409,
                ),
            )
        return await self.request("DELETE", f"supplierproposals/{supplier_proposal_id}")

    async def add_supplier_proposal_line(
        self,
        supplier_proposal_id: int,
        data: Optional[Dict[str, Any]] = None,
        **kwargs,
    ) -> Dict[str, Any]:
        """Add a line to a draft supplier proposal; returns the line id.

        The REST route ``POST /supplierproposals/{id}/line`` (singular) only
        exists on Dolibarr >= 25.0.0; the server tool refuses the call with a
        clear message on older instances.
        """
        payload = self._merge_payload(data, **kwargs)
        if "product_id" in payload:
            payload["fk_product"] = payload.pop("product_id")
        self._map_line_vat(payload)
        return await self.request("POST", f"supplierproposals/{supplier_proposal_id}/line", data=payload)

    # ============================================================================
    # SUPPLIER ORDERS (PURCHASE ORDERS)
    # ============================================================================

    async def get_supplier_orders(
        self,
        limit: int = 20,
        supplier_id: Optional[int] = None,
        status: Optional[str] = None,
        page: int = 0,
        sortfield: Optional[str] = None,
        sortorder: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Get list of supplier orders (purchase orders). ``page`` is zero-based.

        ``supplier_id`` travels as the ``thirdparty_ids`` query parameter; ``status``
        is the native keyword filter (draft, validated, approved, running,
        received_start, received_end, cancelled, refused) - unlike most supplier
        endpoints, no sqlfilters condition is needed.
        """
        params: Dict[str, Any] = {"limit": limit}
        if supplier_id is not None:
            params["thirdparty_ids"] = str(supplier_id)
        if status is not None:
            params["status"] = status
        if page:
            params["page"] = page
        if sortfield:
            params["sortfield"] = sortfield
        if sortorder:
            params["sortorder"] = sortorder

        try:
            result = await self.request("GET", "supplierorders", params=params)
        except DolibarrAPIError as exc:
            # Dolibarr answers 404 when the filtered list is empty.
            if exc.status_code == 404:
                return []
            raise
        return result if isinstance(result, list) else []

    async def get_supplier_order_by_id(self, supplier_order_id: int) -> Dict[str, Any]:
        """Get one supplier order (purchase order), lines included."""
        return await self.request("GET", f"supplierorders/{supplier_order_id}")

    def _prepare_supplier_order_payload(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        aliases = {
            "supplier_id": "socid",
            "project_id": "fk_project",
            "payment_terms_id": "fk_cond_reglement",
            "payment_mode_id": "fk_mode_reglement",
        }
        for alias, field in aliases.items():
            if alias in payload and field not in payload:
                payload[field] = payload.pop(alias)
        if "delivery_date" in payload:
            payload["delivery_date"] = self._date_to_epoch(payload["delivery_date"])
        return payload

    async def create_supplier_order(
        self,
        data: Optional[Dict[str, Any]] = None,
        **kwargs,
    ) -> Dict[str, Any]:
        """Create a draft supplier order (purchase order) for a supplier.

        No lines are sent at creation: the REST POST ignores a ``lines`` array,
        so any ``lines`` argument is dropped. Lines are added afterwards with
        ``add_supplier_order_line`` (Dolibarr 23+). Returns the new id together
        with the draft (PROVn or CO...) reference.
        """
        payload = self._prepare_supplier_order_payload(self._merge_payload(data, **kwargs))
        payload.pop("lines", None)
        payload = self._validate_payload(
            endpoint="supplierorders",
            payload=payload,
            required_fields=["socid"],
        )
        result = await self.request("POST", "supplierorders", data=payload)
        order_id = self._extract_identifier(result)
        ref = None
        try:
            draft = await self.request("GET", f"supplierorders/{order_id}")
            if isinstance(draft, dict):
                ref = draft.get("ref")
        except DolibarrAPIError:
            pass
        return {"id": order_id, "ref": ref}

    async def update_supplier_order(
        self,
        supplier_order_id: int,
        data: Optional[Dict[str, Any]] = None,
        **kwargs,
    ) -> Dict[str, Any]:
        """Update the header of a supplier order (purchase order)."""
        payload = self._prepare_supplier_order_payload(self._merge_payload(data, **kwargs))
        return await self.request("PUT", f"supplierorders/{supplier_order_id}", data=payload)

    async def delete_supplier_order(self, supplier_order_id: int) -> Dict[str, Any]:
        """Delete a supplier order (purchase order), draft only.

        Dolibarr's REST delete has no status guard, so the client refuses an
        order whose status is anything but draft (0) or unreadable.
        """
        self._require_positive_int_id("supplier_order_id", supplier_order_id, endpoint="supplierorders")
        current = await self.request("GET", f"supplierorders/{supplier_order_id}")
        status = self._to_int(current.get("status", current.get("statut")))
        if status != 0:
            message = (
                f"supplier order {supplier_order_id} is not a draft (status {status}) and cannot be "
                "deleted; only draft purchase orders are deleted"
            )
            raise DolibarrValidationError(
                message=message,
                status_code=409,
                response_data=self._build_validation_error(
                    endpoint=f"supplierorders/{supplier_order_id}",
                    message=message,
                    status=409,
                ),
            )
        return await self.request("DELETE", f"supplierorders/{supplier_order_id}")

    async def add_supplier_order_line(
        self,
        supplier_order_id: int,
        data: Optional[Dict[str, Any]] = None,
        **kwargs,
    ) -> Dict[str, Any]:
        """Add a line to a draft supplier order; returns the line id.

        The REST route ``POST /supplierorders/{id}/lines`` only exists on
        Dolibarr >= 23.0.0; the server tool refuses the call with a clear
        message on older instances.
        """
        payload = self._merge_payload(data, **kwargs)
        if "product_id" in payload:
            payload["fk_product"] = payload.pop("product_id")
        self._map_line_vat(payload)
        return await self.request("POST", f"supplierorders/{supplier_order_id}/lines", data=payload)

    async def validate_supplier_order(
        self, supplier_order_id: int, warehouse_id: int = 0, not_trigger: int = 0
    ) -> Dict[str, Any]:
        """Validate a draft supplier order (purchase order)."""
        return await self.request(
            "POST",
            f"supplierorders/{supplier_order_id}/validate",
            data={"idwarehouse": warehouse_id, "not_trigger": not_trigger},
        )

    async def approve_supplier_order(self, supplier_order_id: int, warehouse_id: int = 0, secondlevel: int = 0) -> Dict[str, Any]:
        """Approve a validated supplier order. A JSON body is always sent
        (Dolibarr answers 403 on an empty body, upstream FIXME)."""
        return await self.request(
            "POST",
            f"supplierorders/{supplier_order_id}/approve",
            data={"idwarehouse": warehouse_id, "secondlevel": secondlevel},
        )

    async def send_supplier_order(
        self,
        supplier_order_id: int,
        date: str,
        method: int = 0,
        comment: str = "",
    ) -> Dict[str, Any]:
        """Send an approved supplier order to the supplier (makeorder).

        Neither POST {id}/makeorder nor CommandeFournisseur::commande() checks
        the status on Dolibarr 24.0.x and older (fixed upstream in develop
        only), so the client refuses anything but an approved order (status 2).
        """
        self._require_positive_int_id("supplier_order_id", supplier_order_id, endpoint="supplierorders")
        current = await self.request("GET", f"supplierorders/{supplier_order_id}")
        status = self._to_int(current.get("status", current.get("statut")))
        if status != 2:
            message = (
                f"supplier order {supplier_order_id} is not approved (status {status}) and cannot be "
                "sent; only approved purchase orders are sent to the supplier"
            )
            raise DolibarrValidationError(
                message=message,
                status_code=409,
                response_data=self._build_validation_error(
                    endpoint=f"supplierorders/{supplier_order_id}",
                    message=message,
                    status=409,
                ),
            )
        payload: Dict[str, Any] = {"date": self._date_to_epoch(date), "method": method, "comment": comment}
        return await self.request("POST", f"supplierorders/{supplier_order_id}/makeorder", data=payload)

    async def receive_supplier_order(
        self,
        supplier_order_id: int,
        lines: List[Dict[str, Any]],
        comment: str = "",
        closeopenorder: int = 1,
    ) -> Dict[str, Any]:
        """Receive a sent supplier order (partial or complete).

        The receive route has no status check on Dolibarr 24.0.x and older, so
        the client refuses anything but a sent (3) or partially received (4) order.
        """
        self._require_positive_int_id("supplier_order_id", supplier_order_id, endpoint="supplierorders")
        current = await self.request("GET", f"supplierorders/{supplier_order_id}")
        status = self._to_int(current.get("status", current.get("statut")))
        if status not in (3, 4):
            message = (
                f"supplier order {supplier_order_id} is not sent (status {status}) and cannot be "
                "received; only sent or partially received purchase orders are received"
            )
            raise DolibarrValidationError(
                message=message,
                status_code=409,
                response_data=self._build_validation_error(
                    endpoint=f"supplierorders/{supplier_order_id}",
                    message=message,
                    status=409,
                ),
            )
        payload: Dict[str, Any] = {
            "closeopenorder": closeopenorder,
            "comment": comment,
            "lines": lines,
        }
        return await self.request("POST", f"supplierorders/{supplier_order_id}/receive", data=payload)

    # ============================================================================
    # CONTACT MANAGEMENT
    # ============================================================================

    async def get_contacts(
        self,
        limit: int = 100,
        page: int = 1,
        category_id: Optional[int] = None,
        thirdparty_ids: Optional[List[int]] = None,
    ) -> List[Dict[str, Any]]:
        """Get list of contacts (``page`` starts at 1).

        ``category_id`` maps to the upstream ``category`` parameter (native
        contact tag filter, ``llx_categorie_contact`` — contact categories do
        NOT inherit the parent thirdparty's categories). ``thirdparty_ids``
        restricts the list to the given third parties (upstream
        ``thirdparty_ids`` parameter, sent as a comma-separated list of ints).
        """
        self._validate_list_window(limit, page)
        params: Dict[str, Any] = {"limit": int(limit)}
        self._apply_page(params, page)
        if category_id is not None:
            params["category"] = int(category_id)
        if thirdparty_ids is not None:
            if not thirdparty_ids:
                return []
            params["thirdparty_ids"] = ",".join(str(int(i)) for i in thirdparty_ids)
        return await self._get_list("contacts", params)

    async def get_contact_by_id(self, contact_id: int) -> Dict[str, Any]:
        """Get specific contact by ID."""
        return await self.request("GET", f"contacts/{contact_id}")

    async def create_contact(
        self,
        data: Optional[Dict[str, Any]] = None,
        **kwargs,
    ) -> Dict[str, Any]:
        """Create a new contact."""
        payload = self._merge_payload(data, **kwargs)
        result = await self.request("POST", "contacts", data=payload)
        return self._extract_identifier(result)

    async def update_contact(
        self,
        contact_id: int,
        data: Optional[Dict[str, Any]] = None,
        **kwargs,
    ) -> Dict[str, Any]:
        """Update an existing contact."""
        payload = self._merge_payload(data, **kwargs)
        # PUT /contacts/{id} only writes the third party when socid and fk_soc
        # are both present; a lone one is a silent no-op, so send both.
        for key in ("socid", "fk_soc"):
            if payload.get(key) not in (None, ""):
                payload["socid"] = payload["fk_soc"] = payload[key]
                break
        return await self.request("PUT", f"contacts/{contact_id}", data=payload)

    async def delete_contact(self, contact_id: int) -> Dict[str, Any]:
        """Delete a contact."""
        return await self.request("DELETE", f"contacts/{contact_id}")

    # ============================================================================
    # PROJECT MANAGEMENT
    # ============================================================================

    async def get_projects(
        self,
        limit: int = 100,
        page: int = 1,
        status: Optional[int] = None,
        ref: Optional[str] = None,
        category_id: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """Get list of projects (``page`` starts at 1). ``ref`` filters on the project number by prefix.

        ``category_id`` maps to the upstream ``category`` parameter (native
        project tag filter, ``llx_categorie_project``).
        """
        self._validate_list_window(limit, page)
        params: Dict[str, Any] = {"limit": int(limit)}
        self._apply_page(params, page)
        if status is not None:
            params["status"] = status
        if category_id is not None:
            params["category"] = int(category_id)
        if ref:
            params["sqlfilters"] = f"(t.ref:like:'{self._escape_like_value(ref)}%')"
        return await self._get_list("projects", params)

    async def get_project_by_id(self, project_id: int) -> Dict[str, Any]:
        """Get specific project by ID."""
        return await self.request("GET", f"projects/{project_id}")

    async def search_projects(self, sqlfilters: str, limit: int = 20, category_id: Optional[int] = None) -> List[Dict[str, Any]]:
        """Search projects using SQL filters.

        ``category_id`` maps to the upstream ``category`` parameter (native tag
        filter, ANDed with ``sqlfilters`` upstream).
        """
        self._validate_list_window(limit, 1)
        params: Dict[str, Any] = {"limit": limit, "sqlfilters": sqlfilters}
        if category_id is not None:
            params["category"] = int(category_id)
        return await self._get_list("projects", params)

    async def create_project(self, data: Optional[Dict[str, Any]] = None, **kwargs) -> Dict[str, Any]:
        """Create a new project."""
        payload = self._merge_payload(data, **kwargs)
        payload = self._validate_payload(
            endpoint="projects",
            payload=payload,
            required_fields=["ref", "name", "socid"],
            aliases={"name": ["title"]},
            non_empty_fields=["socid"],
        )
        result = await self.request("POST", "projects", data=payload)
        return self._extract_identifier(result)

    async def update_project(self, project_id: int, data: Optional[Dict[str, Any]] = None, **kwargs) -> Dict[str, Any]:
        """Update an existing project."""
        payload = self._merge_payload(data, **kwargs)
        return await self.request("PUT", f"projects/{project_id}", data=payload)

    async def delete_project(self, project_id: int) -> Dict[str, Any]:
        """Delete a project."""
        return await self.request("DELETE", f"projects/{project_id}")

    # ============================================================================
    # PROJECT TASKS & CONSUMED TIME (timespent)
    # ============================================================================

    @staticmethod
    def _timespent_date(value: Any) -> str:
        """Normalize a timespent date to ``YYYY-MM-DD HH:MM:SS`` in UTC.

        Accepted inputs: an epoch timestamp, an explicitly-zoned ISO string
        (converted to UTC), a naive ``YYYY-MM-DD HH:MM:SS`` string (passed
        through; the API stores it as UTC) or a bare ``YYYY-MM-DD`` (midnight
        UTC, the hour is ignored by the server).
        """
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return datetime.fromtimestamp(int(value), timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        text = str(value).strip()
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
            return f"{text} 00:00:00"
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}", text):
            return text.replace("T", " ")
        parsed = datetime.fromisoformat(text)
        if parsed.tzinfo is not None:
            return parsed.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        raise DolibarrValidationError(
            f"Invalid date {value!r}: expected YYYY-MM-DD[ HH:MM:SS], a Unix timestamp, or a zoned ISO string",
            status_code=400,
        )

    @staticmethod
    def _clean_timespent_line(row: Dict[str, Any]) -> Dict[str, Any]:
        """Map a raw ``timespent_line_*`` row to clean field names.

        The bare ``date``/``duration``/``fk_user`` fields of such rows are
        always null; the real values live behind the ``timespent_line_``
        prefix, which is stripped here.
        """
        entry: Dict[str, Any] = {}
        for key, val in row.items():
            if key.startswith("timespent_line_"):
                entry[key.removeprefix("timespent_line_")] = val
        for key in ("id", "date", "datehour", "duration", "fk_user"):
            if entry.get(key) not in (None, ""):
                entry[key] = int(entry[key])
        return entry

    async def create_task(self, project_id: int, ref: str, label: str, **kwargs) -> Dict[str, Any]:
        """Create a task on a project (``POST /tasks``).

        ``ref`` is required by the API and becomes the final task reference
        (no ``TK`` auto-generation); ``label`` is the task title.
        """
        payload = self._merge_payload(None, fk_project=int(project_id), ref=ref, label=label, **kwargs)
        payload = self._validate_payload(endpoint="tasks", payload=payload, required_fields=["ref", "label", "fk_project"])
        result = await self.request("POST", "tasks", data=payload)
        return self._extract_identifier(result)

    async def add_task_time(self, task_id: int, date: Any, duration: int, user_id: int = 0, note: str = "") -> Dict[str, Any]:
        """Add a consumed-time entry to a task (``POST /tasks/{id}/addtimespent``).

        ``date`` is stored as UTC (see :meth:`_timespent_date`), ``duration``
        is in seconds, ``user_id`` 0 means the connected user.
        """
        payload = {"date": self._timespent_date(date), "duration": int(duration), "user_id": int(user_id), "note": note or ""}
        return await self.request("POST", f"tasks/{int(task_id)}/addtimespent", data=payload)

    async def update_task_time(
        self, task_id: int, timespent_id: int, date: Any, duration: int, user_id: int = 0, note: str = ""
    ) -> Dict[str, Any]:
        """Correct a consumed-time entry (``PUT /tasks/{id}/timespent/{timespent_id}``), same fields as :meth:`add_task_time`."""
        payload = {"date": self._timespent_date(date), "duration": int(duration), "user_id": int(user_id), "note": note or ""}
        return await self.request("PUT", f"tasks/{int(task_id)}/timespent/{int(timespent_id)}", data=payload)

    async def delete_task_time(self, task_id: int, timespent_id: int) -> Dict[str, Any]:
        """Delete a consumed-time entry (``DELETE /tasks/{id}/timespent/{timespent_id}``)."""
        return await self.request("DELETE", f"tasks/{int(task_id)}/timespent/{int(timespent_id)}")

    async def get_task_timespent(self, task_id: int) -> Dict[str, Any]:
        """Consumed-time entries of one task with clean field names.

        Tries ``GET /tasks/{id}/timespent`` (newer Dolibarr: list of
        ``timespent_line_*`` rows); on 404 falls back to
        ``GET /tasks/{id}?includetimespent=2`` whose ``lines`` carry the same
        fields. ``total_duration`` (seconds) is surfaced in both cases.
        """
        try:
            rows = await self.request("GET", f"tasks/{int(task_id)}/timespent")
            entries = [self._clean_timespent_line(r) for r in rows] if isinstance(rows, list) else []
        except DolibarrAPIError as exc:
            if exc.status_code != 404:
                raise
            task = await self.request("GET", f"tasks/{int(task_id)}", params={"includetimespent": 2})
            entries = [self._clean_timespent_line(r) for r in (task.get("lines") or []) if isinstance(r, dict)]
        return {
            "task_id": int(task_id),
            "total_duration": sum(int(e.get("duration") or 0) for e in entries),
            "entries": entries,
        }

    async def get_project_timespent(self, project_id: int) -> Dict[str, Any]:
        """Consolidated consumed time of a project.

        Tries ``GET /projects/{id}/timespent`` (newer Dolibarr: consolidated
        ``total_duration`` in element ``[0]``); on 404 or an empty result it
        falls back to direct reads: the project-scoped task list
        (``GET /projects/{id}/tasks``) can wrongly return empty, so an empty
        list is retried via ``GET /tasks?sqlfilters=(t.fk_projet:=:<id>)``,
        and each task's entries are read with :meth:`get_task_timespent`.
        """
        project_id = int(project_id)
        try:
            rows = await self.request("GET", f"projects/{project_id}/timespent")
        except DolibarrAPIError as exc:
            if exc.status_code != 404:
                raise
            rows = None
        if isinstance(rows, list) and rows and isinstance(rows[0], dict) and rows[0].get("total_duration") is not None:
            lines = [self._clean_timespent_line(r) for r in rows[1:] if isinstance(r, dict)]
            return {"project_id": project_id, "total_duration": int(rows[0]["total_duration"] or 0), "entries": lines}

        task_rows: Any = await self.request("GET", f"projects/{project_id}/tasks", params={"limit": 100})
        if not isinstance(task_rows, list) or not task_rows:
            task_rows = await self.request("GET", "tasks", params={"limit": 100, "sqlfilters": f"(t.fk_projet:=:{project_id})"})
        task_rows = task_rows if isinstance(task_rows, list) else []
        entries: List[Dict[str, Any]] = []
        for task in task_rows:
            task_id = int(task.get("id") or task.get("rowid") or 0)
            if not task_id:
                continue
            for entry in (await self.get_task_timespent(task_id))["entries"]:
                entry["task_id"] = task_id
                entries.append(entry)
        return {
            "project_id": project_id,
            "total_duration": sum(int(e.get("duration") or 0) for e in entries),
            "entries": entries,
        }

    # ============================================================================
    # INTERVENTIONS (fichinter)
    # ============================================================================

    @staticmethod
    def _compact_intervention(row: Dict[str, Any]) -> Dict[str, Any]:
        """Map a raw intervention row to a compact summary."""
        summary: Dict[str, Any] = {}
        for key in ("id", "ref", "socid", "fk_project", "status", "description"):
            if key in row:
                summary[key] = row[key]
        for key in ("id", "socid", "fk_project", "status"):
            if summary.get(key) not in (None, ""):
                summary[key] = int(summary[key])
        return summary

    @staticmethod
    def _compact_intervention_line(row: Dict[str, Any]) -> Dict[str, Any]:
        """Map a raw intervention line to ``id``/``desc``/``date``/``duration``."""
        line: Dict[str, Any] = {}
        for key in ("id", "desc", "date", "duration"):
            if key in row:
                line[key] = row[key]
        for key in ("id", "date", "duration"):
            if line.get(key) not in (None, ""):
                line[key] = int(line[key])
        return line

    @staticmethod
    def _epoch_date(value: Any) -> int:
        """Normalize a date to a Unix timestamp (naive strings are read as UTC)."""
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return int(value)
        text = str(value).strip()
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
            text = f"{text} 00:00:00"
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}", text):
            parsed = datetime.strptime(text.replace("T", " "), "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
            return int(parsed.timestamp())
        parsed = datetime.fromisoformat(text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return int(parsed.astimezone(timezone.utc).timestamp())

    async def get_interventions(self, limit: int = 100, page: int = 1, ref: Optional[str] = None) -> List[Dict[str, Any]]:
        """Compact list of intervention sheets (``GET /interventions``). ``ref`` filters on the sheet number by prefix."""
        params: Dict[str, Any] = {"limit": limit}
        self._apply_page(params, page)
        if ref:
            params["sqlfilters"] = f"(t.ref:like:'{self._escape_like_value(ref)}%')"
        rows = await self._get_list("interventions", params)
        return [self._compact_intervention(r) for r in rows]

    async def get_intervention(self, intervention_id: int) -> Dict[str, Any]:
        """One intervention sheet with compact lines (``GET /interventions/{id}``).

        Raw line objects carry dozens of null fields; only ``id``, ``desc``,
        ``date`` (Unix timestamp) and ``duration`` (seconds) are kept.
        """
        sheet = await self.request("GET", f"interventions/{int(intervention_id)}")
        lines = sheet.get("lines")
        if isinstance(lines, list):
            sheet["lines"] = [self._compact_intervention_line(line) for line in lines if isinstance(line, dict)]
        return sheet

    async def create_intervention(self, project_id: int, socid: int, description: str, **kwargs) -> Dict[str, Any]:
        """Create a project-linked intervention sheet (``POST /interventions``).

        The API requires ``socid``, ``fk_project`` and ``description``.
        """
        payload = self._merge_payload(None, socid=int(socid), fk_project=int(project_id), description=description, **kwargs)
        payload = self._validate_payload(
            endpoint="interventions", payload=payload, required_fields=["socid", "fk_project", "description"]
        )
        result = await self.request("POST", "interventions", data=payload)
        return self._extract_identifier(result)

    async def add_intervention_line(self, intervention_id: int, description: str, date: Any, duration: int) -> Dict[str, Any]:
        """Add a line to an intervention sheet (``POST /interventions/{id}/lines``).

        ``date`` is a Unix timestamp (string dates are read as UTC), ``duration``
        is in seconds. The write side requires ``description`` (not ``desc``);
        the pinned Dolibarr 21.0.0 validates the duration under the French wire
        name ``duree``, so both spellings are sent with the same value.
        """
        seconds = int(duration)
        payload = {
            "description": description,
            "date": self._epoch_date(date),
            "duration": seconds,
            "duree": seconds,
        }
        return await self.request("POST", f"interventions/{int(intervention_id)}/lines", data=payload)

    # ============================================================================
    # AGENDA EVENTS
    # ============================================================================

    async def _resolve_event_type_code(self, event_type: Any) -> str:
        """Resolve an agenda event type code (``AC_TEL``) or dictionary id to the wire code.

        Ids are assigned by the instance, so numeric types are resolved through
        the ``event_types`` dictionary rather than hardcoded.
        """
        if event_type is None or isinstance(event_type, bool):
            raise DolibarrValidationError("Provide 'type_code' or 'type'", status_code=400)
        rows = await self.get_dictionary("event_types")
        if isinstance(event_type, int) or str(event_type).strip().isdigit():
            type_id = int(event_type)
            for row in rows:
                if int(row["id"]) == type_id:
                    return str(row["code"])
            raise DolibarrValidationError(
                f"Unknown agenda event type id {type_id}: pass a code listed by "
                "get_dictionary('event_types') (e.g. AC_TEL) or its numeric id.",
                status_code=400,
            )
        text = str(event_type).strip()
        for row in rows:
            if str(row.get("code", "")).upper() == text.upper():
                return str(row["code"])
        raise DolibarrValidationError(
            f"Unknown agenda event type '{event_type}': pass a code listed by "
            "get_dictionary('event_types') (e.g. AC_TEL) or its numeric id.",
            status_code=400,
        )

    async def create_agenda_event(
        self,
        label: str,
        datep: Any,
        datef: Any,
        userownerid: int,
        type_code: Optional[Any] = None,
        type: Optional[int] = None,
        socid: Optional[int] = None,
        percentage: Optional[int] = None,
        note: Optional[str] = None,
        contact_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Create an agenda event (``POST /agendaevents``).

        The write side requires ``userownerid`` and ``type_code`` (the field name
        ``type`` is rejected on the wire); ``type_code``/``type`` are resolved to
        the code through the ``event_types`` dictionary. ``datep``/``datef`` are
        Unix timestamps (naive date strings are read as UTC). ``socid`` links a
        third party, ``note`` is stored as ``note_private``. ``contact_id`` is
        sent but NOT persisted by upstream Dolibarr.
        """
        code = await self._resolve_event_type_code(type if type is not None else type_code)
        payload: Dict[str, Any] = {
            "type_code": code,
            "userownerid": int(userownerid),
            "label": label,
            "datep": self._epoch_date(datep),
            "datef": self._epoch_date(datef),
        }
        if socid is not None:
            payload["socid"] = int(socid)
        if percentage is not None:
            payload["percentage"] = int(percentage)
        if note:
            payload["note_private"] = note
        if contact_id is not None:
            payload["contact_id"] = int(contact_id)
        payload = self._validate_payload(
            endpoint="agendaevents", payload=payload, required_fields=["type_code", "userownerid", "label", "datep", "datef"]
        )
        result = await self.request("POST", "agendaevents", data=payload)
        return self._extract_identifier(result)

    async def get_agenda_event(self, event_id: int) -> Dict[str, Any]:
        """Get one agenda event by id (``GET /agendaevents/{id}``)."""
        return await self.request("GET", f"agendaevents/{int(event_id)}")

    # ============================================================================
    # DOCUMENTS (attached / generated files)
    # ============================================================================

    async def get_documents(
        self,
        modulepart: str,
        ref: Optional[str] = None,
        id: Optional[int] = None,
        subdir: Optional[str] = None,
        filename_contains: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """List files attached to an object (GET /documents).

        A 404 "does not return any document" means the object has no attached
        file: return an empty list instead of raising. Moduleparts the listing
        endpoint does not implement (tax, bank, ...) raise as usual.
        ``filename_contains`` filters the listed files on their name/label
        (case-insensitive substring; the listing endpoint has no server-side
        filename filter, so this is applied locally).
        """
        params: Dict[str, Any] = {"modulepart": modulepart}
        if ref:
            params["ref"] = ref
        if id is not None:
            params["id"] = id
        if subdir:
            params["subdir"] = subdir
        try:
            result = await self.request("GET", "documents", params=params)
        except DolibarrAPIError as exc:
            if exc.status_code == 404 and "does not return any document" in exc.message:
                return []
            raise
        rows: List[Dict[str, Any]] = result if isinstance(result, list) else []
        if filename_contains:
            needle = filename_contains.lower()
            rows = [
                row for row in rows if needle in str(row.get("name") or row.get("label") or row.get("fullname") or "").lower()
            ]
        return rows

    @staticmethod
    def _file_op_modulepart(modulepart: str) -> str:
        """Modulepart name for the download/delete endpoints.

        On Dolibarr 21 those endpoints name the supplier-invoice module
        'invoice_supplier'; 'supplier_invoice' is only valid for list/upload.
        """
        return "invoice_supplier" if modulepart == "supplier_invoice" else modulepart

    async def download_document(self, modulepart: str, original_file: str) -> Dict[str, Any]:
        """Download one file (GET /documents/download); content is base64-encoded."""
        params = {"modulepart": self._file_op_modulepart(modulepart), "original_file": original_file}
        return await self.request("GET", "documents/download", params=params)

    @staticmethod
    def _document_original_file(
        modulepart: str,
        filename: str,
        ref: Optional[str] = None,
        id: Optional[int] = None,
        subdir: Optional[str] = None,
    ) -> str:
        """Relative path of an uploaded file, per Dolibarr's conventions.

        - ``supplier_invoice``: ``{id mod 10}/{floor(id/10) mod 10}/{ref}/{filename}``
          (the numeric prefix is derived from the Dolibarr id),
        - ``tax``: ``subdir`` is the social-charge rowid,
        - ``bank``: ``subdir`` is ``{account_id}/statement/{num}`` (num = YYYYMM),
        - everything else: ``{ref}/{filename}``.
        """
        if modulepart == "supplier_invoice":
            if id is None or not ref:
                raise DolibarrValidationError(
                    "modulepart 'supplier_invoice' needs both 'ref' and 'id' to compute the file path",
                    status_code=400,
                )
            prefix = f"{int(id) % 10}/{(int(id) // 10) % 10}/{ref}"
        else:
            prefix = subdir or ref or ""
        return f"{prefix}/{filename}" if prefix else filename

    async def upload_document(
        self,
        modulepart: str,
        filename: str,
        filecontent: str,
        ref: Optional[str] = None,
        id: Optional[int] = None,
        subdir: Optional[str] = None,
        overwrite: bool = True,
    ) -> Dict[str, Any]:
        """Upload a base64-encoded file (POST /documents/upload).

        All fields go in the JSON body — the query string fails beyond ~8 KB.
        Returns the stored file name and its computed ``original_file`` path.
        """
        payload: Dict[str, Any] = {
            "modulepart": modulepart,
            "filename": filename,
            "filecontent": filecontent,
            "fileencoding": "base64",
            "overwriteifexists": 1 if overwrite else 0,
        }
        if ref:
            payload["ref"] = ref
        if subdir:
            payload["subdir"] = subdir
        stored = await self.request("POST", "documents/upload", data=payload)
        return {
            "filename": stored if isinstance(stored, str) and stored else filename,
            "original_file": self._document_original_file(modulepart, filename, ref=ref, id=id, subdir=subdir),
            "modulepart": modulepart,
        }

    async def delete_document(self, modulepart: str, original_file: str) -> Dict[str, Any]:
        """Delete an attached file (DELETE /documents).

        A 404 "File not found" (already deleted) counts as success.
        """
        params = {"modulepart": self._file_op_modulepart(modulepart), "original_file": original_file}
        try:
            return await self.request("DELETE", "documents", params=params)
        except DolibarrAPIError as exc:
            if exc.status_code == 404:
                return {"success": {"code": 200, "message": f"File not found (already deleted): {original_file}"}}
            raise

    # ============================================================================
    # MEMBER MANAGEMENT
    # ============================================================================

    async def get_members(self, limit: int = 100, page: int = 1, category_id: Optional[int] = None) -> List[Dict[str, Any]]:
        """Get list of members (``page`` starts at 1).

        ``category_id`` maps to the upstream ``category`` parameter (native
        member tag filter, ``llx_categorie_member``).
        """
        self._validate_list_window(limit, page)
        params: Dict[str, Any] = {"limit": int(limit)}
        self._apply_page(params, page)
        if category_id is not None:
            params["category"] = int(category_id)
        return await self._get_list("members", params)

    # ============================================================================
    # TICKET MANAGEMENT
    # ============================================================================

    async def get_tickets(self, limit: int = 100, page: int = 1, status: Optional[int] = None) -> List[Dict[str, Any]]:
        """Get list of tickets.

        When ``status`` is None the open tickets are returned (excluding closed
        and cancelled). The Dolibarr ``status`` query parameter is unreliable for
        tickets, so filtering is done via ``sqlfilters`` on ``t.fk_statut``.
        ``page`` starts at 1.
        """
        params: Dict[str, Any] = {"limit": limit}
        self._apply_page(params, page)
        if status is not None:
            params["sqlfilters"] = f"(t.fk_statut:=:{int(status)})"
        else:
            params["sqlfilters"] = "(t.fk_statut:!=:8) and (t.fk_statut:!=:9)"
        return await self._get_list("tickets", params)

    async def get_ticket_by_ref(self, ref: str) -> Dict[str, Any]:
        """Get a specific ticket by its business reference (e.g. ``TI1046``).

        The response includes the ``messages`` array and the ``track_id`` needed
        to post new messages.
        """
        return await self.request("GET", f"tickets/ref/{quote(ref, safe='')}")

    async def search_tickets(self, sqlfilters: str, limit: int = 20) -> List[Dict[str, Any]]:
        """Search tickets using SQL filters."""
        params = {"limit": limit, "sqlfilters": sqlfilters}
        return await self._get_list("tickets", params)

    async def create_ticket(self, data: Optional[Dict[str, Any]] = None, **kwargs) -> Dict[str, Any]:
        """Create a new ticket.

        Dolibarr requires ``subject`` and ``message``. ``socid`` links the ticket
        to a thirdparty and is accepted via the ``fk_soc`` alias as well.
        """
        payload = self._merge_payload(data, **kwargs)
        payload = self._validate_payload(
            endpoint="tickets",
            payload=payload,
            required_fields=["subject", "message"],
            aliases={"socid": ["fk_soc"]},
            non_empty_fields=["subject", "message"],
        )
        result = await self.request("POST", "tickets", data=payload)
        return self._extract_identifier(result)

    async def _resolve_ticket_track_id(self, ref: str) -> str:
        """Resolve a ticket reference to its ``track_id``."""
        ticket = await self.get_ticket_by_ref(ref)
        track_id = ticket.get("track_id") if isinstance(ticket, dict) else None
        if not track_id:
            error_data = self._build_validation_error(
                endpoint="tickets/messages",
                invalid_fields=[{"field": "ref", "message": f"no track_id found for ticket ref '{ref}'"}],
                message=f"Could not resolve track_id for ticket ref '{ref}'",
            )
            raise DolibarrValidationError(
                message=error_data["message"],
                status_code=error_data["status"],
                response_data=error_data,
            )
        return track_id

    async def add_ticket_message(self, data: Optional[Dict[str, Any]] = None, **kwargs) -> Dict[str, Any]:
        """Add a message to a ticket.

        The Dolibarr endpoint ``POST /tickets/messages`` requires ``track_id`` and
        ``message``. For convenience a ``ref`` may be supplied instead of
        ``track_id``; it is resolved to the matching ``track_id`` first.
        """
        payload = self._merge_payload(data, **kwargs)
        payload = self._validate_payload(
            endpoint="tickets/messages",
            payload=payload,
            required_fields=["message"],
            required_any_of=[["track_id", "ref"]],
            non_empty_fields=["message"],
        )

        if not payload.get("track_id"):
            payload["track_id"] = await self._resolve_ticket_track_id(payload["ref"])
        # ``ref`` is not part of the API payload; drop it before sending.
        payload.pop("ref", None)

        return await self.request("POST", "tickets/messages", data=payload)

    async def update_ticket(
        self,
        ticket_id: Optional[int] = None,
        ref: Optional[str] = None,
        data: Optional[Dict[str, Any]] = None,
        **kwargs,
    ) -> Dict[str, Any]:
        """Update an existing ticket.

        The Dolibarr ``PUT`` endpoint only accepts the numeric id. When only a
        ``ref`` is known it is resolved to the internal id first.
        """
        payload = self._merge_payload(data, **kwargs)
        if ticket_id is None:
            if not ref:
                error_data = self._build_validation_error(
                    endpoint="tickets",
                    missing_fields=["ticket_id or ref"],
                    message="Validation failed (missing: ticket_id or ref)",
                )
                raise DolibarrValidationError(
                    message=error_data["message"],
                    status_code=error_data["status"],
                    response_data=error_data,
                )
            ticket = await self.get_ticket_by_ref(ref)
            ticket_id = ticket.get("id") if isinstance(ticket, dict) else None
            if not ticket_id:
                error_data = self._build_validation_error(
                    endpoint="tickets",
                    invalid_fields=[{"field": "ref", "message": f"no ticket found for ref '{ref}'"}],
                    message=f"Could not resolve ticket id for ref '{ref}'",
                )
                raise DolibarrValidationError(
                    message=error_data["message"],
                    status_code=error_data["status"],
                    response_data=error_data,
                )
        return await self.request("PUT", f"tickets/{ticket_id}", data=payload)

    # ============================================================================
    # SOCIAL CONTRIBUTIONS (charges and taxes)
    # ============================================================================

    #: Raw French field name accepted by the API but rejected on write; written
    #: split so spellcheckers do not flag it.
    _RAW_PERIOD_FIELD = "perio" "de"

    def _social_contribution_payload(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Send only the server-side field names to /socialcontributions.

        The endpoint accepts ``fk_type`` and ``period`` only: ``type`` and the
        raw French period field are rejected with a 400. ``date_ech`` and
        ``period`` are sent as integer Unix timestamps. ``paye`` cannot be set
        by POST/PUT (it follows the payments), so it is dropped if present.
        """
        payload = dict(payload)
        if "type" in payload:
            payload["fk_type"] = payload.pop("type")
        if self._RAW_PERIOD_FIELD in payload:
            payload["period"] = payload.pop(self._RAW_PERIOD_FIELD)
        payload.pop("paye", None)
        for field in ("date_ech", "period"):
            if field in payload and payload[field] not in (None, ""):
                # Instance convention: midnight UTC (a local-midnight timestamp would
                # be truncated to the previous day by the server's date column).
                value = payload[field]
                if not isinstance(value, (int, float)):
                    value = datetime.strptime(str(value), "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp()
                payload[field] = int(value)
        return payload

    async def get_social_contributions(
        self,
        limit: int = 100,
        page: int = 1,
        period: Optional[Any] = None,
        type: Optional[int] = None,
        paid: Optional[bool] = None,
    ) -> List[Dict[str, Any]]:
        """List social contributions (``page`` starts at 1).

        ``period`` (YYYY-MM-DD or timestamp), ``type`` (fk_type) and ``paid``
        filter client-side: the endpoint honors only one sqlfilter condition,
        so combined server-side filters would silently return 0 rows.
        """
        params: Dict[str, Any] = {"limit": limit}
        self._apply_page(params, page)
        rows = await self._get_list("socialcontributions", params)

        period_date = None
        if period not in (None, ""):
            value = (
                period
                if isinstance(period, (int, float))
                else datetime.strptime(str(period), "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp()
            )
            period_date = datetime.fromtimestamp(int(value), timezone.utc).date()

        result: List[Dict[str, Any]] = []
        for row in rows:
            if type is not None and self._to_int(row.get("type", row.get("fk_type"))) != int(type):
                continue
            if period_date is not None:
                row_period = row.get("period", row.get(self._RAW_PERIOD_FIELD))
                if row_period in (None, "") or datetime.fromtimestamp(int(row_period), timezone.utc).date() != period_date:
                    continue
            if paid is not None and (int(row.get("paye") or 0) == 1) != bool(paid):
                continue
            result.append(row)
        return result

    async def create_social_contribution(
        self,
        data: Optional[Dict[str, Any]] = None,
        **kwargs,
    ) -> Dict[str, Any]:
        """Create a social contribution (charge/tax) via ``POST /socialcontributions``.

        Friendly names are accepted: ``type`` is sent as ``fk_type`` and
        the raw French period field as ``period`` - never ``type`` or the raw
        French period field. Returns the new id.
        """
        payload = self._merge_payload(data, **kwargs)
        payload = self._validate_payload(
            endpoint="socialcontributions",
            payload=payload,
            required_fields=["fk_type", "date_ech", "period", "amount", "label"],
            aliases={"fk_type": ["type"], "period": [self._RAW_PERIOD_FIELD]},
        )
        payload = self._social_contribution_payload(payload)
        result = await self.request("POST", "socialcontributions", data=payload)
        return self._extract_identifier(result)

    async def update_social_contribution(
        self,
        contribution_id: int,
        data: Optional[Dict[str, Any]] = None,
        **kwargs,
    ) -> Dict[str, Any]:
        """Update a social contribution via ``PUT /socialcontributions/{id}``.

        Same friendly-name translation as :meth:`create_social_contribution`.
        """
        payload = self._social_contribution_payload(self._merge_payload(data, **kwargs))
        return await self.request("PUT", f"socialcontributions/{contribution_id}", data=payload)

    async def add_social_contribution_payment(
        self,
        contribution_id: int,
        amount: float,
        payment_mode: Any,
        accountid: Optional[int] = None,
        payment_date: Any = None,
        num_payment: Optional[str] = None,
        note: Optional[str] = None,
        closepaidcontrib: bool = True,
    ) -> Dict[str, Any]:
        """Record a payment on a social contribution via ``POST /socialcontributions/{id}/payments``.

        Sends ``datepaye`` (integer timestamp), ``amount``, ``paiementtype``
        (numeric mode id; codes resolved via the ``payment_types`` dictionary),
        ``accountid`` (creates the linked bank line), and optional
        ``num_payment``, ``note``, ``closepaidcontrib``. The charge's ``paye``
        flag follows these payments. Returns the new payment id.
        """
        payload: Dict[str, Any] = {
            "datepaye": self._payment_datepaye(payment_date),
            "amount": amount,
            "paiementtype": await self._resolve_payment_mode_id(payment_mode),
            "closepaidcontrib": 1 if closepaidcontrib else 0,
        }
        if accountid is not None:
            payload["accountid"] = int(accountid)
        if num_payment:
            payload["num_payment"] = str(num_payment)
        if note:
            payload["note"] = str(note)
        return await self.request("POST", f"socialcontributions/{contribution_id}/payments", data=payload)

    # ============================================================================
    # VAT PAYMENTS (API only)
    # ============================================================================

    async def pay_vat(
        self,
        declaration_id: int,
        amount: float,
        datepaye: Any,
        payment_type_id: int,
        accountid: int,
        num_payment: Optional[str] = None,
        note: Optional[str] = None,
        closepaidvat: int = 1,
    ) -> Dict[str, Any]:
        """Record a payment on a VAT declaration via POST /vatpayments/{id}/payments.

        API-only (requires Dolibarr >= 25, endpoint added by PR #39088 and fixed by
        PR #40767). The endpoint writes the payment (llx_payment_vat) and its bank
        line (llx_bank) in a single transaction and marks the declaration paid when
        fully settled. Dolibarr error bodies (400/404) are relayed verbatim by
        _make_request.

        @param declaration_id  llx_tva.rowid of the VAT declaration ({id} in the URL)
        @param amount          payment amount, positive (the bank line is signed negative server-side)
        @param datepaye       unix timestamp or 'YYYY-MM-DD' (taken at noon, as the UI form)
        @param payment_type_id llx_c_paiement id (VIR=2, PRE=3, CB=6 on this instance)
        @param accountid       bank account id (llx_bank_account.rowid), required when bank module is on
        @param num_payment     optional payment reference (stored as num_chq on the bank line)
        @param note            optional note
        @param closepaidvat    1 (default) to set llx_tva.paye=1 when fully paid, 0 otherwise
        """
        if not isinstance(declaration_id, int) or declaration_id <= 0:
            raise DolibarrValidationError(
                message="declaration_id must be a positive integer",
                status_code=400,
                response_data=self._build_validation_error(
                    endpoint=f"vatpayments/{declaration_id}/payments",
                    message="declaration_id must be a positive integer",
                ),
            )
        if not isinstance(amount, (int, float)) or isinstance(amount, bool) or amount <= 0:
            raise DolibarrValidationError(
                message="amount must be a positive number",
                status_code=400,
                response_data=self._build_validation_error(
                    endpoint=f"vatpayments/{declaration_id}/payments",
                    message="amount must be a positive number",
                ),
            )
        if isinstance(datepaye, str):
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}([ T]\d{2}:\d{2}(:\d{2})?)?", datepaye):
                raise DolibarrValidationError(
                    message="datepaye must be a unix timestamp or a date YYYY-MM-DD",
                    status_code=400,
                    response_data=self._build_validation_error(
                        endpoint=f"vatpayments/{declaration_id}/payments",
                        message="datepaye must be a unix timestamp or a date YYYY-MM-DD",
                    ),
                )
        elif not isinstance(datepaye, int) or isinstance(datepaye, bool) or datepaye <= 0:
            raise DolibarrValidationError(
                message="datepaye must be a unix timestamp or a date YYYY-MM-DD",
                status_code=400,
                response_data=self._build_validation_error(
                    endpoint=f"vatpayments/{declaration_id}/payments",
                    message="datepaye must be a unix timestamp or a date YYYY-MM-DD",
                ),
            )

        payload: Dict[str, Any] = {
            "datepaye": datepaye,
            "amount": amount,
            "paiementtype": payment_type_id,
            "accountid": accountid,
            "closepaidvat": closepaidvat,
        }
        if num_payment is not None:
            payload["num_payment"] = num_payment
        if note is not None:
            payload["note"] = note

        return await self.request("POST", f"vatpayments/{declaration_id}/payments", data=payload)

    # ============================================================================
    # EMAILING (email templates & mass mailings, Dolibarr >= 23)
    # ============================================================================

    async def get_email_templates(
        self,
        limit: int = 100,
        page: int = 1,
        type_template: Optional[str] = None,
        active: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """List email templates via ``GET /emailtemplates`` (``page`` starts at 1).

        ``type_template`` (e.g. 'facture_send', 'propal_send') and ``active``
        (0/1) filter client-side: the endpoint honors only one sqlfilters
        condition, so combined server-side filters would silently return 0 rows.
        """
        params: Dict[str, Any] = {"limit": limit}
        self._apply_page(params, page)
        rows = await self._get_list("emailtemplates", params)
        result: List[Dict[str, Any]] = []
        for row in rows:
            if type_template is not None and row.get("type_template") != type_template:
                continue
            if active is not None and self._to_int(row.get("active")) != int(active):
                continue
            result.append(row)
        return result

    async def get_email_template(
        self,
        template_id: Optional[int] = None,
        label: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Fetch one email template by id (``GET /emailtemplates/{id}``).

        Or by exact label via ``GET /emailtemplates/label/{label}`` when only
        ``label`` is given. One of the two is required.
        """
        if template_id is not None:
            return await self.request("GET", f"emailtemplates/{template_id}")
        if label:
            return await self.request("GET", f"emailtemplates/label/{quote(str(label), safe='')}")
        raise DolibarrValidationError(
            message="template_id or label is required",
            status_code=400,
            response_data=self._build_validation_error(
                endpoint="emailtemplates",
                message="template_id or label is required",
            ),
        )

    async def create_email_template(
        self,
        data: Optional[Dict[str, Any]] = None,
        **kwargs,
    ) -> Dict[str, Any]:
        """Create an email template via ``POST /emailtemplates``.

        Dolibarr requires ``label``, ``topic`` and ``type_template`` (a 400
        '<field> field missing' is returned otherwise). Other writable fields:
        ``content`` (HTML allowed), ``lang``, ``active``, ``private``,
        ``fk_user``, ``joinfiles``, ``position``, ``enabled``, ``module``.
        Returns the new template id.
        """
        payload = self._merge_payload(data, **kwargs)
        payload = self._validate_payload(
            endpoint="emailtemplates",
            payload=payload,
            required_fields=["label", "topic", "type_template"],
        )
        result = await self.request("POST", "emailtemplates", data=payload)
        return self._extract_identifier(result)

    async def get_mailings(self, limit: int = 100, page: int = 1) -> List[Dict[str, Any]]:
        """List mass mailings via ``GET /mailings`` (``page`` starts at 1)."""
        params: Dict[str, Any] = {"limit": limit}
        self._apply_page(params, page)
        return await self._get_list("mailings", params)

    async def get_mailing(self, mailing_id: int) -> Dict[str, Any]:
        """Fetch one mass mailing via ``GET /mailings/{id}``."""
        return await self.request("GET", f"mailings/{mailing_id}")

    async def get_mailing_targets(self, mailing_id: int, limit: int = 100, page: int = 1) -> List[Dict[str, Any]]:
        """List the recipients of a mass mailing via ``GET /mailings/{id}/targets``.

        Target status codes: 0=not sent, 1=sent, 2=read, 3=read and unsubscribed,
        -1=error. ``other`` holds the ';'-separated values substituted as
        ``__OTHER1__``..``__OTHER5__`` in the mailing body.
        """
        params: Dict[str, Any] = {"limit": limit}
        self._apply_page(params, page)
        rows = await self._get_list(f"mailings/{mailing_id}/targets", params)
        return rows

    async def create_mailing(
        self,
        title: str,
        subject: str,
        body: str,
        email_from: str,
        **kwargs,
    ) -> Dict[str, Any]:
        """Create a mass mailing (email campaign) via ``POST /mailings``.

        The REST class checks ``title``/``sujet``/``body``, and Mailing::create()
        also refuses to save without ``email_from`` (Dolibarr answers
        'ErrorFieldRequired MailFrom'), so ``email_from`` is required here.
        ``subject`` is sent as ``sujet``. Returns the new mailing id.

        Dolibarr exposes no REST endpoint to send a mailing: the campaign is
        validated then sent from the Dolibarr Mailing UI, which requires an
        explicit human confirmation. Compliance rules (GDPR, French CPCE
        art. L. 34-5, CNIL) apply to the recipient list.
        """
        payload = self._merge_payload({"title": title, "sujet": subject, "body": body, "email_from": email_from}, **kwargs)
        payload = self._validate_payload(
            endpoint="mailings",
            payload=payload,
            required_fields=["title", "sujet", "body", "email_from"],
        )
        result = await self.request("POST", "mailings", data=payload)
        return self._extract_identifier(result)

    async def add_mailing_target(
        self,
        mailing_id: int,
        email: str,
        lastname: Optional[str] = None,
        firstname: Optional[str] = None,
        other: Optional[str] = None,
        **kwargs,
    ) -> Dict[str, Any]:
        """Add one recipient to a mass mailing via ``POST /mailings/{id}/createTarget``.

        The REST class requires ``fk_mailing`` and ``email`` in the payload;
        ``fk_mailing`` is injected from ``mailing_id`` to stay consistent with the
        URL. ``lastname``/``firstname`` feed the ``__LASTNAME__``/``__FIRSTNAME__``
        substitution variables, ``other`` is one ';'-separated string feeding
        ``__OTHER1__``..``__OTHER5__``. Returns the new target id.
        """
        if not isinstance(mailing_id, int) or isinstance(mailing_id, bool) or mailing_id <= 0:
            raise DolibarrValidationError(
                message="mailing_id must be a positive integer",
                status_code=400,
                response_data=self._build_validation_error(
                    endpoint=f"mailings/{mailing_id}/createTarget",
                    message="mailing_id must be a positive integer",
                ),
            )
        if not email or "@" not in str(email):
            raise DolibarrValidationError(
                message="email must be a valid email address",
                status_code=400,
                response_data=self._build_validation_error(
                    endpoint=f"mailings/{mailing_id}/createTarget",
                    message="email must be a valid email address",
                ),
            )
        payload: Dict[str, Any] = {"fk_mailing": mailing_id, "email": str(email)}
        if lastname:
            payload["lastname"] = str(lastname)
        if firstname:
            payload["firstname"] = str(firstname)
        if other is not None:
            payload["other"] = str(other)
        payload = self._merge_payload(payload, **kwargs)
        result = await self.request("POST", f"mailings/{mailing_id}/createTarget", data=payload)
        return self._extract_identifier(result)

    def _require_positive_int_id(self, field: str, value: Any, endpoint: str) -> None:
        """Raise a 400 DolibarrValidationError unless ``value`` is a positive integer."""
        if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
            message = f"{field} must be a positive integer"
            raise DolibarrValidationError(
                message=message,
                status_code=400,
                response_data=self._build_validation_error(
                    endpoint=endpoint,
                    message=message,
                    invalid_fields=[{"field": field, "reason": "must be a positive integer"}],
                ),
            )

    async def update_email_template(
        self,
        template_id: int,
        data: Optional[Dict[str, Any]] = None,
        **kwargs,
    ) -> Dict[str, Any]:
        """Update an email template via ``PUT /emailtemplates/{id}`` (partial update).

        Dolibarr fetches the template first and applies only the given fields,
        so unspecified fields keep their value. The fields ``id`` and ``datec``
        are refused by Dolibarr, and a non-admin user can only update templates
        they own (``fk_user`` check). Returns the updated template.
        """
        self._require_positive_int_id("template_id", template_id, endpoint=f"emailtemplates/{template_id}")
        payload = self._merge_payload(data, **kwargs)
        for forbidden in ("id", "datec"):
            if forbidden in payload:
                message = f"field '{forbidden}' cannot be updated (refused by Dolibarr)"
                raise DolibarrValidationError(
                    message=message,
                    status_code=400,
                    response_data=self._build_validation_error(
                        endpoint=f"emailtemplates/{template_id}",
                        message=message,
                        invalid_fields=[{"field": forbidden, "reason": "not updatable"}],
                    ),
                )
        if not payload:
            message = "at least one field to update is required"
            raise DolibarrValidationError(
                message=message,
                status_code=400,
                response_data=self._build_validation_error(
                    endpoint=f"emailtemplates/{template_id}",
                    message=message,
                ),
            )
        return await self.request("PUT", f"emailtemplates/{template_id}", data=payload)

    async def delete_email_template(self, template_id: int) -> Dict[str, Any]:
        """Delete an email template via ``DELETE /emailtemplates/{id}``.

        A non-admin user can only delete templates they own (``fk_user`` check).
        Deleting a template never touches sent mailings or their recipient traces.
        """
        self._require_positive_int_id("template_id", template_id, endpoint=f"emailtemplates/{template_id}")
        return await self.request("DELETE", f"emailtemplates/{template_id}")

    async def update_mailing(
        self,
        mailing_id: int,
        title: Optional[str] = None,
        subject: Optional[str] = None,
        body: Optional[str] = None,
        email_from: Optional[str] = None,
        **kwargs,
    ) -> Dict[str, Any]:
        """Update a mass mailing via ``PUT /mailings/{id}`` (partial update).

        Dolibarr fetches the campaign first and applies only the given fields
        (``subject`` is sent as ``sujet``), so unspecified fields keep their
        value. Refuses a campaign that was already sent (status 2=sent
        partially, 3=sent completely): the record of what was sent must stay
        authentic. Returns the updated mailing.
        """
        self._require_positive_int_id("mailing_id", mailing_id, endpoint=f"mailings/{mailing_id}")
        payload: Dict[str, Any] = {}
        if title is not None:
            payload["title"] = title
        if subject is not None:
            payload["sujet"] = subject
        if body is not None:
            payload["body"] = body
        if email_from is not None:
            payload["email_from"] = email_from
        payload = self._merge_payload(payload, **kwargs)
        if not payload:
            message = "at least one field to update is required"
            raise DolibarrValidationError(
                message=message,
                status_code=400,
                response_data=self._build_validation_error(
                    endpoint=f"mailings/{mailing_id}",
                    message=message,
                ),
            )
        current = await self.request("GET", f"mailings/{mailing_id}")
        status = self._to_int(current.get("status", current.get("statut")))
        if status in (2, 3):
            message = (
                f"mailing {mailing_id} was already sent (status {status}: 2=sent partially, "
                "3=sent completely) and cannot be edited: the record of what was sent must "
                "stay authentic"
            )
            raise DolibarrValidationError(
                message=message,
                status_code=409,
                response_data=self._build_validation_error(
                    endpoint=f"mailings/{mailing_id}",
                    message=message,
                    status=409,
                ),
            )
        return await self.request("PUT", f"mailings/{mailing_id}", data=payload)

    async def delete_mailing(self, mailing_id: int) -> Dict[str, Any]:
        """Delete a mass mailing via ``DELETE /mailings/{id}``.

        Refuses a campaign that was already sent (status 2 or 3), or one that
        has any recipient with a sent trace (target status 1=sent, 2=read,
        3=read and unsubscribed): traces of already-sent mailings are never
        deleted, and Dolibarr would delete the recipients along with the
        campaign. A draft or validated campaign whose recipients were all
        unsent (status 0 or -1) can be deleted.
        """
        self._require_positive_int_id("mailing_id", mailing_id, endpoint=f"mailings/{mailing_id}")
        current = await self.request("GET", f"mailings/{mailing_id}")
        status = self._to_int(current.get("status", current.get("statut")))
        if status in (2, 3):
            message = (
                f"mailing {mailing_id} was already sent (status {status}) and cannot be deleted: "
                "traces of already-sent mailings are preserved (archive it from the Dolibarr "
                "Mailing UI instead)"
            )
            raise DolibarrValidationError(
                message=message,
                status_code=409,
                response_data=self._build_validation_error(
                    endpoint=f"mailings/{mailing_id}",
                    message=message,
                    status=409,
                ),
            )
        # A sent campaign can be reset to draft in Dolibarr while its recipients
        # keep their sent status, so the recipients are scanned too.
        page = 1
        while True:
            rows = await self.get_mailing_targets(mailing_id, limit=100, page=page)
            for row in rows:
                target_status = self._to_int(row.get("statut", row.get("status")))
                if target_status in (1, 2, 3):
                    message = (
                        f"mailing {mailing_id} has recipient(s) with a sent trace (target status "
                        f"{target_status}: 1=sent, 2=read, 3=read and unsubscribed) and cannot be "
                        "deleted: traces of already-sent mailings are preserved"
                    )
                    raise DolibarrValidationError(
                        message=message,
                        status_code=409,
                        response_data=self._build_validation_error(
                            endpoint=f"mailings/{mailing_id}",
                            message=message,
                            status=409,
                        ),
                    )
            if len(rows) < 100:
                break
            page += 1
        return await self.request("DELETE", f"mailings/{mailing_id}")

    # ============================================================================
    # EXTRAFIELDS (definitions + values on objects, FR-17)
    # ============================================================================

    @staticmethod
    def _flatten_extrafield_map(data: Any) -> List[Dict[str, Any]]:
        """Flatten the upstream nested map ``{elementtype: {attrname: {...}}}`` (FR-17.1).

        Each record carries the definition fields plus ``elementtype`` and ``name``
        (the attrname). An empty upstream answer (``[]``) yields ``[]``.
        """
        records: List[Dict[str, Any]] = []
        if not isinstance(data, dict):
            return records
        for elementtype, attrs in data.items():
            if not isinstance(attrs, dict):
                continue
            for name, definition in attrs.items():
                if not isinstance(definition, dict):
                    continue
                record = dict(definition)
                record["elementtype"] = elementtype
                record["name"] = name
                records.append(record)
        return records

    @staticmethod
    def _extrafield_definition_endpoint(elementtype: str, attrname: str) -> str:
        """Build ``setup/extrafields/{elementtype}/{attrname}`` (normalized, quoted segments)."""
        elementtype = _normalize_extrafield_elementtype(elementtype)
        return f"setup/extrafields/{quote(str(elementtype), safe='')}/{quote(str(attrname), safe='')}"

    async def get_extrafields(self, elementtype: Optional[str] = None, sqlfilters: Optional[str] = None) -> List[Dict[str, Any]]:
        """List extrafield definitions via ``GET /setup/extrafields`` (FR-17.1).

        Admin-only upstream (the GET list also allows the logins listed in the
        ``API_LOGINS_ALLOWED_FOR_GET_EXTRAFIELDS`` constant); a 403 surfaces through
        the standard structured error. ``elementtype`` aliases are normalized
        client-side; ``sqlfilters`` is a RAW passthrough (same trust level as
        ``extra_sqlfilters`` elsewhere — the whole string is not escaped). The
        upstream nested map is flattened into a list of records; ``[]`` yields ``[]``.
        """
        params: Dict[str, Any] = {}
        if elementtype:
            params["elementtype"] = _normalize_extrafield_elementtype(elementtype)
        if sqlfilters:
            params["sqlfilters"] = sqlfilters
        result = await self.request("GET", "setup/extrafields", params=params)
        return self._flatten_extrafield_map(result)

    async def get_extrafield(self, elementtype: str, attrname: str) -> Dict[str, Any]:
        """Fetch one extrafield definition (FR-17.2) via ``GET /setup/extrafields/{elementtype}/{attrname}``.

        The single-record nested map is flattened to one flat record (with
        ``elementtype`` + ``name``); an upstream 404 propagates as a structured error.
        Admin-only upstream.
        """
        result = await self.request("GET", self._extrafield_definition_endpoint(elementtype, attrname))
        records = self._flatten_extrafield_map(result)
        return records[0] if records else {}

    async def create_extrafield(
        self, elementtype: str, attrname: str, data: Optional[Dict[str, Any]] = None, **kwargs
    ) -> Dict[str, Any]:
        """Create an extrafield definition (FR-17.3) via ``POST /setup/extrafields/{elementtype}/{attrname}``.

        Admin-only upstream; no alias mapping upstream on POST, so ``elementtype`` is
        normalized client-side. Upstream requires ``label`` (400 if absent) and
        answers 409 on a duplicate; ``type`` is required by the tool schema. Optional
        body fields: ``size``, ``pos``, ``unique``, ``required``, ``default``,
        ``param``, ``alwayseditable``, ``perms``, ``list``, ``help``, ``computed``,
        ``totalizable``, ``printable``, ``langfile``. Upstream returns a raw int id,
        wrapped here as ``{"id": ...}``.
        """
        endpoint = self._extrafield_definition_endpoint(elementtype, attrname)
        payload = self._merge_payload(data, **kwargs)
        payload = self._validate_payload(endpoint=endpoint, payload=payload, required_fields=["label", "type"])
        result = await self.request("POST", endpoint, data=payload)
        return {"id": self._extract_identifier(result)}

    async def update_extrafield(
        self, elementtype: str, attrname: str, data: Optional[Dict[str, Any]] = None, **kwargs
    ) -> Dict[str, Any]:
        """Update an extrafield definition (FR-17.4) via ``PUT /setup/extrafields/{elementtype}/{attrname}``.

        Upstream quirk: PUT requires ``label`` and reads ~16 keys directly, so a
        partial body would NULL the unmentioned fields. The client therefore GETs the
        current definition first (404 propagates), merges the provided fields over it
        (GET key ``langs`` maps to PUT key ``langfile``; a field you don't pass keeps
        its current value) and PUTs the full merged record built from exactly the keys
        upstream reads. Admin-only upstream. Returns ``{"id": ...}``.
        """
        endpoint = self._extrafield_definition_endpoint(elementtype, attrname)
        current = await self.get_extrafield(elementtype, attrname)
        provided = self._merge_payload(data, **kwargs)
        merged: Dict[str, Any] = {}
        for key in _EXTRAFIELD_PUT_KEYS:
            value = provided.get(key)
            if value is None:
                value = current.get("langs") if key == "langfile" else current.get(key)
            if value is not None:
                merged[key] = value
        result = await self.request("PUT", endpoint, data=merged)
        return {"id": self._extract_identifier(result)}

    async def delete_extrafield(self, elementtype: str, attrname: str) -> Dict[str, Any]:
        """Delete an extrafield definition (FR-17.5) via ``DELETE /setup/extrafields/{elementtype}/{attrname}``.

        Admin-only upstream; no alias mapping upstream on DELETE, so ``elementtype``
        is normalized client-side. An upstream 404 propagates as a structured error.
        """
        return await self.request("DELETE", self._extrafield_definition_endpoint(elementtype, attrname))

    def _object_extrafield_route(self, object_type: str) -> str:
        """Map a curated ``object_type`` to its REST route (FR-17.8); invalid → 400 validation error."""
        route = _OBJECT_EXTRAFIELD_ROUTES.get(object_type)
        if route is None:
            message = f"invalid object_type {object_type!r}: must be one of {sorted(_OBJECT_EXTRAFIELD_ROUTES)}"
            raise DolibarrValidationError(
                message=message,
                status_code=400,
                response_data=self._build_validation_error(
                    endpoint=str(object_type),
                    message=message,
                    invalid_fields=[{"field": "object_type", "reason": "unknown object type"}],
                ),
            )
        return route

    async def get_object_extrafields(self, object_type: str, object_id: int) -> Dict[str, Any]:
        """Read the extrafield VALUES of an object (FR-17.8) via ``GET {route}/{id}``.

        Extracts the ``array_options`` dict of the object GET response (missing/None
        → ``{}``) and strips ONE leading ``options_`` prefix from each key, returning
        ``{attrname: value}``. ``object_type`` maps to the route through the curated
        14-value enum; an invalid value is a client-side validation error.
        """
        route = self._object_extrafield_route(object_type)
        result = await self.request("GET", f"{route}/{object_id}")
        options = result.get("array_options") if isinstance(result, dict) else None
        if not isinstance(options, dict):
            return {}
        return {key.removeprefix("options_"): value for key, value in options.items()}

    async def set_object_extrafields(self, object_type: str, object_id: int, values: Dict[str, Any]) -> Dict[str, Any]:
        """Set extrafield VALUES on an object (FR-17.9) via ``PUT {route}/{id}``.

        Body: ``{"array_options": {"options_<attrname>": value, ...}}`` — keys are
        prefixed with ``options_`` unless already prefixed. Partial updates are safe
        on Dolibarr >= 20.0.4 (PR #29237: upstream fetches the object first and
        applies only the provided keys; destructive on 17.0–18.0.6/20.0.0–20.0.3).
        ``values`` keys are validated against ``^[a-zA-Z0-9_]+$`` client-side.
        ``intervention`` is refused (upstream PUT exists only since Dolibarr 22.0.0).
        Upstream caveats surface as structured errors: ticket PUT 409 on
        closed/canceled tickets, invoice/supplier-invoice protected fields. On
        success the object is re-read and the fresh ``{attrname: value}`` map is
        returned.
        """
        route = self._object_extrafield_route(object_type)
        endpoint = f"{route}/{object_id}"
        if object_type == "intervention":
            message = (
                "setting extrafield values on 'intervention' is refused: the upstream "
                "PUT /interventions/{id} endpoint exists only since Dolibarr 22.0.0"
            )
            raise DolibarrValidationError(
                message=message,
                status_code=400,
                response_data=self._build_validation_error(
                    endpoint=endpoint,
                    message=message,
                    invalid_fields=[{"field": "object_type", "reason": "intervention set refused (upstream PUT since 22.0.0)"}],
                ),
            )
        self._require_positive_int_id("object_id", object_id, endpoint=endpoint)
        if not isinstance(values, dict):
            message = "values must be an object mapping extrafield names to values"
            raise DolibarrValidationError(
                message=message,
                status_code=400,
                response_data=self._build_validation_error(
                    endpoint=endpoint,
                    message=message,
                    invalid_fields=[{"field": "values", "reason": "must be an object"}],
                ),
            )
        for key in values:
            if not isinstance(key, str) or not re.fullmatch(r"[a-zA-Z0-9_]+", key):
                message = f"invalid extrafield name {key!r}: must match ^[a-zA-Z0-9_]+$"
                raise DolibarrValidationError(
                    message=message,
                    status_code=400,
                    response_data=self._build_validation_error(
                        endpoint=endpoint,
                        message=message,
                        invalid_fields=[{"field": str(key), "reason": "must match ^[a-zA-Z0-9_]+$"}],
                    ),
                )
        array_options = {key if key.startswith("options_") else f"options_{key}": value for key, value in values.items()}
        await self.request("PUT", endpoint, data={"array_options": array_options})
        return await self.get_object_extrafields(object_type, object_id)

    # ============================================================================
    # RAW API CALL
    # ============================================================================

    async def dolibarr_raw_api(
        self, method: str, endpoint: str, params: Optional[Dict] = None, data: Optional[Dict] = None
    ) -> Dict[str, Any]:
        """Make raw API call to any Dolibarr endpoint."""
        return await self.request(method, endpoint, params=params, data=data)
