"""Main client for AGR Curation API with modular data source support.

This refactored client supports three data access methods:
- REST API (api): Traditional REST endpoints
- GraphQL (graphql): GraphQL API for flexible queries
- Database (db): Direct database queries via SQL
"""

import logging
import re
import socket
import threading
from datetime import datetime, timezone
from enum import Enum
from http.cookiejar import DefaultCookiePolicy
from types import TracebackType
from typing import Optional, Dict, Any, List, Sequence, Set, Tuple, Union, Type, Callable

import requests
from requests.adapters import HTTPAdapter
from requests.auth import AuthBase
from sqlalchemy.engine import Engine
from urllib3.exceptions import TimeoutError as Urllib3TimeoutError

from agr_cognito_py import get_authentication_token, generate_headers

from .api_methods import APIMethods
from .db_methods import DatabaseMethods, DatabaseConfig, LiteratureESConfig
from .exceptions import (
    AGRAPIError,
    AGRAuthenticationError,
    AGRConnectionError,
    AGRRateLimitError,
    AGRServiceUnavailableError,
    AGRTimeoutError,
    AGRValidationError,
)
from .graphql_methods import GraphQLMethods
from .models import (
    APIConfig,
    Gene,
    NCBITaxonTerm,
    OntologyTerm,
    OntologyTermResult,
    AlleleGeneAssociationResult,
    ReferenceResult,
    VocabularyTermResult,
    ExpressionAnnotation,
    Allele,
    APIResponse,
    AffectedGenomicModel,
)

logger = logging.getLogger(__name__)

_AUTH_SCHEME_SECRET_RE = re.compile(r"(?i)\b(Bearer|APIToken|Basic|Token)\s+[^\s\",;'}\]]+")
_AUTH_HEADER_SECRET_RE = re.compile(
    r"""(?i)(["']?authorization["']?\s*[:=]\s*["']?)(?:(?:Bearer|APIToken|Basic|Token)\s+)?[^\s"',;}\]]+"""
)
_NON_SECRET_HEADER_KEYS = frozenset({"content-type", "accept", "user-agent"})


class _NoNetrcAuth(AuthBase):
    """Preserve explicit Authorization headers and prevent requests from overriding them via .netrc."""

    def __call__(self, request: requests.PreparedRequest) -> requests.PreparedRequest:
        return request


class _RejectAllCookiesPolicy(DefaultCookiePolicy):
    """Keep the shared pooled requests.Session stateless (never retain Set-Cookie headers)."""

    def set_ok(self, cookie: Any, request: Any) -> bool:
        return False


def _validate_auth_token(token: str) -> str:
    """Reject malformed tokens containing control characters before building HTTP headers."""
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in token):
        raise AGRAuthenticationError("Invalid authentication token format")
    cleaned = token.strip()
    if not cleaned:
        raise AGRAuthenticationError("Authentication token must not be blank")
    return cleaned


def _is_timeout_exception(exc: BaseException) -> bool:
    """Return True if exc or any wrapped cause/arg represents a socket or urllib3 timeout."""
    seen: Set[int] = set()
    stack: List[BaseException] = [exc]
    while stack:
        current = stack.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, (requests.Timeout, TimeoutError, socket.timeout, Urllib3TimeoutError)):
            return True
        if current.__cause__ is not None:
            stack.append(current.__cause__)
        if current.__context__ is not None:
            stack.append(current.__context__)
        for arg in current.args:
            if isinstance(arg, BaseException):
                stack.append(arg)
    return False


class DataSource(str, Enum):
    """Supported data sources."""

    API = "api"
    GRAPHQL = "graphql"
    DATABASE = "db"


class AGRCurationAPIClient:
    """Client for interacting with AGR A-Team Curation API.

    This client supports multiple data access methods with automatic fallback:
    - Database: Direct SQL queries for high-performance bulk access (fastest)
    - GraphQL: Efficient queries with flexible field selection
    - REST API: Full-featured API with all entity types (fallback)

    When no data source is specified, each method call automatically tries the
    fastest available source in order: db -> graphql -> api. If a call fails,
    it automatically falls back to the next best source.

    Args:
        config: API configuration object, dictionary, or None for defaults
        data_source: Primary data source to use ('api', 'graphql', 'db', or None).
            If None, tries each source with automatic fallback. Can be overridden per method call.

    Example:
        # Automatic fallback per call (db -> graphql -> api)
        client = AGRCurationAPIClient()
        genes = client.get_genes(taxon="NCBITaxon:6239", limit=10)

        # Force use of GraphQL for all requests
        client = AGRCurationAPIClient(data_source="graphql")
        genes = client.get_genes(data_provider="WB", limit=10)

        # Force use of direct database access
        client = AGRCurationAPIClient(data_source="db")
        genes = client.get_genes(taxon="NCBITaxon:6239", limit=100)
    """

    def __init__(
        self,
        config: Union[APIConfig, Dict[str, Any], None] = None,
        data_source: Union[DataSource, str, None] = None,
        token_provider: Optional[Callable[[], Optional[str]]] = None,
        db_config: Optional[DatabaseConfig] = None,
        db_engine: Optional[Engine] = None,
        literature_es_config: Optional[LiteratureESConfig] = None,
    ):
        """Initialize the API client.

        Args:
            config: API configuration object, dictionary, or None for defaults
            data_source: Primary data source ('api', 'graphql', or 'db').
                If None, each call will try db -> graphql -> api with automatic fallback.
            token_provider: Optional callable returning a fresh auth token for REST/GraphQL
                requests (e.g. a refreshable M2M Cognito token supplier).
            db_config: Optional explicit DatabaseConfig for isolated database access.
            db_engine: Optional caller-managed SQLAlchemy Engine for DatabaseMethods.
            literature_es_config: Optional LiteratureESConfig for literature ES queries.
        """
        if config is None:
            config = APIConfig()  # type: ignore[call-arg]
        elif isinstance(config, dict):
            config = APIConfig(**config)

        self.config = config
        self.base_url = str(self.config.base_url).rstrip("/")
        self._token_provider = token_provider
        self._db_config = db_config
        self._db_engine = db_engine
        self._literature_es_config = literature_es_config

        # Authentication token and HTTP session are lazily initialized under _lock
        self._lock = threading.Lock()
        self._auth_token_initialized = False
        self._http_session: Optional[requests.Session] = None
        self._http_semaphore = threading.BoundedSemaphore(self.config.pool_maxsize)

        # Initialize data access modules
        self._api_methods = APIMethods(self._make_request)
        self._graphql_methods = GraphQLMethods(self._make_graphql_request)
        self._db_methods: Optional[DatabaseMethods] = None  # Lazy initialization

        # Store data source preference (None means auto-fallback per call)
        if data_source is not None:
            # Convert string to enum if needed
            if isinstance(data_source, str):
                data_source = DataSource(data_source.lower())
        self.data_source = data_source

    @property
    def api(self) -> APIMethods:
        """Direct access to REST API methods (bypasses automatic data-source fallback)."""
        return self._api_methods

    @property
    def db(self) -> DatabaseMethods:
        """Direct access to database methods (bypasses automatic data-source fallback)."""
        return self._get_db_methods()

    def _get_http_session(self) -> requests.Session:
        """Get or create a stateless pooled requests.Session with zero implicit adapter retries."""
        with self._lock:
            if self._http_session is None:
                session = requests.Session()
                session.cookies.set_policy(_RejectAllCookiesPolicy())
                adapter = HTTPAdapter(
                    pool_connections=self.config.pool_connections,
                    pool_maxsize=self.config.pool_maxsize,
                    max_retries=0,
                )
                session.mount("https://", adapter)
                session.mount("http://", adapter)
                self._http_session = session
            return self._http_session

    def _request_timeout(self) -> Tuple[float, float]:
        """Return (connect_timeout, read_timeout) in seconds."""
        read_seconds = float(self.config.timeout.total_seconds())
        connect_seconds = (
            float(self.config.connect_timeout.total_seconds())
            if self.config.connect_timeout is not None
            else read_seconds
        )
        return (connect_seconds, read_seconds)

    def _get_db_methods(self) -> DatabaseMethods:
        """Get or create database methods instance (thread-safe lazy initialization)."""
        with self._lock:
            if self._db_methods is None:
                self._db_methods = DatabaseMethods(
                    config=self._db_config or DatabaseConfig(),
                    literature_es_config=self._literature_es_config,
                    engine=self._db_engine,
                )
            return self._db_methods

    def _get_auth_token(self) -> Optional[str]:
        """Get authentication token, initializing lazily if needed.

        When a ``token_provider`` is configured, calls it on every request so
        callers can refresh short-lived OAuth tokens cleanly. When ``auth_mode``
        is ``"api_token"``, uses only ``config.auth_token`` (or ``token_provider``)
        and never falls back to Cognito admin credentials.
        """
        if self._token_provider is not None:
            try:
                return self._token_provider()
            except Exception as exc:
                raise AGRAuthenticationError(
                    f"Authentication token provider failed ({type(exc).__name__})"
                ) from None

        if self.config.auth_mode == "api_token":
            return self.config.auth_token

        with self._lock:
            if not self.config.auth_token:
                try:
                    token = get_authentication_token()
                except Exception as e:
                    logger.warning(f"Failed to get authentication token ({type(e).__name__}). API/GraphQL calls may fail.")
                    return None
                if token is None or token == "":
                    return None
                validated = _validate_auth_token(token)
                self.config.auth_token = validated
                self._auth_token_initialized = True
            else:
                self._auth_token_initialized = True
            return self.config.auth_token

    def _execute_with_fallback(
        self,
        db_func: Optional[Callable[[], Any]],
        graphql_func: Optional[Callable[[], Any]],
        api_func: Optional[Callable[[], Any]],
        method_name: str = "method",
    ) -> Any:
        """Execute a function with automatic fallback through data sources.

        Tries data sources in order: db -> graphql -> api
        Falls back to next source if current one fails.

        Args:
            db_func: Callable for database implementation (or None if not available)
            graphql_func: Callable for GraphQL implementation (or None if not available)
            api_func: Callable for API implementation (or None if not available)
            method_name: Name of the method being called (for logging)

        Returns:
            Result from the first successful data source

        Raises:
            AGRAuthenticationError: If authentication fails (not retried)
            AGRAPIError: If all available data sources fail
        """
        errors = []
        auth_error = None

        # Try database first
        if db_func is not None:
            try:
                logger.debug(f"{method_name}: Trying database")
                result = db_func()
                logger.info(f"{method_name}: Successfully used database")
                return result
            except AGRAuthenticationError as e:
                # Authentication errors should not trigger fallback
                auth_error = e
                logger.debug(f"{method_name}: Database authentication failed: {e}")
                errors.append(f"Database: {str(e)}")
            except Exception as e:
                logger.debug(f"{method_name}: Database failed: {e}")
                errors.append(f"Database: {str(e)}")

        # Try GraphQL next
        if graphql_func is not None:
            try:
                logger.debug(f"{method_name}: Trying GraphQL")
                result = graphql_func()
                logger.info(f"{method_name}: Successfully used GraphQL")
                return result
            except AGRAuthenticationError as e:
                # Authentication errors should not trigger fallback
                auth_error = e
                logger.debug(f"{method_name}: GraphQL authentication failed: {e}")
                errors.append(f"GraphQL: {str(e)}")
            except Exception as e:
                logger.debug(f"{method_name}: GraphQL failed: {e}")
                errors.append(f"GraphQL: {str(e)}")

        # Try API last
        if api_func is not None:
            try:
                logger.debug(f"{method_name}: Trying API")
                result = api_func()
                logger.info(f"{method_name}: Successfully used API")
                return result
            except AGRAuthenticationError as e:
                # Authentication errors should not trigger fallback
                auth_error = e
                logger.debug(f"{method_name}: API authentication failed: {e}")
                errors.append(f"API: {str(e)}")
            except Exception as e:
                logger.debug(f"{method_name}: API failed: {e}")
                errors.append(f"API: {str(e)}")

        # If all sources failed with authentication errors, raise authentication error
        if auth_error is not None:
            raise auth_error

        # All sources failed with other errors
        error_msg = f"{method_name}: All data sources failed. " + "; ".join(errors)
        raise AGRAPIError(error_msg)

    def _get_headers(self) -> Dict[str, str]:
        """Get headers with validated authentication token (lazily initialized)."""
        headers: Dict[str, str] = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.config.headers:
            for key, value in self.config.headers.items():
                if any(ord(ch) < 32 or ord(ch) == 127 for ch in str(key)) or any(
                    ord(ch) < 32 or ord(ch) == 127 for ch in str(value)
                ):
                    raise AGRValidationError("Invalid control character in configured HTTP header")
                headers[key] = value
        token = self._get_auth_token()
        if token is not None:
            validated_token = _validate_auth_token(token)
            if self.config.auth_mode == "api_token":
                headers["Authorization"] = f"APIToken {validated_token}"
            else:
                headers.update(dict(generate_headers(validated_token)))
        return headers

    def close(self) -> None:
        """Close pooled HTTP and database resources owned by this client."""
        with self._lock:
            session = self._http_session
            self._http_session = None
            db_methods = self._db_methods
        if session is not None:
            session.close()
        if db_methods is not None:
            db_methods.close()

    def __enter__(self) -> "AGRCurationAPIClient":
        """Context manager entry."""
        return self

    def __exit__(
        self, exc_type: Optional[Type[BaseException]], exc_val: Optional[BaseException], exc_tb: Optional[TracebackType]
    ) -> None:
        """Context manager exit."""
        self.close()

    def _apply_data_provider_filter(
        self, req_data: Dict[str, Any], data_provider: Optional[str], field_name: str = "dataProvider.abbreviation"
    ) -> None:
        """Apply data provider filter to request data."""
        if data_provider:
            if "searchFilters" not in req_data:
                req_data["searchFilters"] = {}

            req_data["searchFilters"]["dataProviderFilter"] = {
                field_name: {"queryString": data_provider, "tokenOperator": "OR"}
            }

    def _apply_taxon_filter(
        self, req_data: Dict[str, Any], taxon: Optional[str], field_name: str = "taxon.curie"
    ) -> None:
        """Apply taxon filter to request data."""
        if taxon:
            if "searchFilters" not in req_data:
                req_data["searchFilters"] = {}

            req_data["searchFilters"]["taxonFilter"] = {field_name: {"queryString": taxon, "tokenOperator": "OR"}}

    def _apply_date_sorting(self, req_data: Dict[str, Any], updated_after: Optional[Union[str, datetime]]) -> None:
        """Apply date sorting to request data."""
        if updated_after:
            req_data["sortOrders"] = [{"field": "dbDateUpdated", "order": -1}]

    def _filter_by_date(
        self, items: List[Any], updated_after: Optional[Union[str, datetime]], date_field: str = "dbDateUpdated"
    ) -> List[Any]:
        """Filter items by date."""
        if not updated_after:
            return items

        # Convert to datetime if needed and ensure it's timezone-aware
        if isinstance(updated_after, str):
            if "Z" in updated_after or "+" in updated_after:
                threshold = datetime.fromisoformat(updated_after.replace("Z", "+00:00"))
            else:
                threshold = datetime.fromisoformat(updated_after).replace(tzinfo=timezone.utc)
        else:
            if updated_after.tzinfo is None:
                threshold = updated_after.replace(tzinfo=timezone.utc)
            else:
                threshold = updated_after

        filtered = []
        for item in items:
            item_date = getattr(item, date_field, None)
            if item_date:
                if isinstance(item_date, str):
                    if "Z" in item_date or "+" in item_date:
                        item_datetime = datetime.fromisoformat(item_date.replace("Z", "+00:00"))
                    else:
                        item_datetime = datetime.fromisoformat(item_date).replace(tzinfo=timezone.utc)
                elif isinstance(item_date, datetime):
                    if item_date.tzinfo is None:
                        item_datetime = item_date.replace(tzinfo=timezone.utc)
                    else:
                        item_datetime = item_date
                else:
                    continue

                if item_datetime > threshold:
                    filtered.append(item)
            else:
                continue

        return filtered

    def _collect_sensitive_values(self, request_headers: Optional[Dict[str, str]] = None) -> List[str]:
        """Collect active credential/header values that must be redacted from error snippets."""
        secrets: Set[str] = set()
        if self.config.auth_token:
            stripped = self.config.auth_token.strip()
            if stripped:
                secrets.add(stripped)
        for header_map in (self.config.headers or {}, request_headers or {}):
            for key, value in header_map.items():
                key_lower = str(key).strip().lower()
                if key_lower in _NON_SECRET_HEADER_KEYS:
                    continue
                val_str = str(value).strip()
                if not val_str:
                    continue
                collapsed_val = " ".join(val_str.split())
                if key_lower == "authorization":
                    secrets.add(val_str)
                    if collapsed_val:
                        secrets.add(collapsed_val)
                    parts = val_str.split(None, 1)
                    if len(parts) == 2 and parts[1].strip():
                        secrets.add(parts[1].strip())
                        secrets.add(" ".join(parts[1].split()))
                elif len(val_str) >= 4:
                    secrets.add(val_str)
                    if collapsed_val and len(collapsed_val) >= 4:
                        secrets.add(collapsed_val)
        return sorted(secrets, key=len, reverse=True)

    @staticmethod
    def _redact_diagnostic_text(text: str, redact_values: Sequence[str] = ()) -> str:
        """Redact exact credentials and auth header patterns before normalizing whitespace."""
        sanitized = text
        for secret in redact_values:
            if secret:
                sanitized = sanitized.replace(secret, "[REDACTED]")
        sanitized = " ".join(sanitized.split())
        for secret in redact_values:
            if secret:
                sanitized = sanitized.replace(secret, "[REDACTED]")
        sanitized = _AUTH_HEADER_SECRET_RE.sub(r"\1[REDACTED]", sanitized)
        sanitized = _AUTH_SCHEME_SECRET_RE.sub(r"\1 [REDACTED]", sanitized)
        return sanitized

    @classmethod
    def _extract_error_body_snippet(
        cls,
        response: requests.Response,
        max_chars: int = 500,
        redact_values: Sequence[str] = (),
    ) -> str:
        """Return a redacted, single-line, truncated error response body snippet for diagnostics."""
        raw_text = getattr(response, "text", None)
        if not isinstance(raw_text, str) or not raw_text.strip():
            return ""
        cleaned = cls._redact_diagnostic_text(raw_text, redact_values=redact_values)
        if not cleaned:
            return ""
        if len(cleaned) > max_chars:
            return f"{cleaned[:max_chars]}..."
        return cleaned

    def _raise_for_http_status(
        self,
        response: requests.Response,
        context: str = "HTTP error",
        *,
        include_body: bool = False,
        request_headers: Optional[Dict[str, str]] = None,
    ) -> None:
        """Map non-200 HTTP responses to typed AGRAPIError subclasses."""
        status = response.status_code
        redact_values = self._collect_sensitive_values(request_headers)
        raw_reason = response.reason if isinstance(response.reason, str) and response.reason.strip() else "Unknown"
        reason = self._redact_diagnostic_text(raw_reason, redact_values=redact_values) or "Unknown"
        if status == 401:
            raise AGRAuthenticationError("Authentication failed", status_code=401)
        if status == 403:
            raise AGRAuthenticationError("Authorization failed", status_code=403)
        body_snippet = (
            self._extract_error_body_snippet(
                response,
                redact_values=redact_values,
            )
            if include_body
            else ""
        )
        body_suffix = f" - {body_snippet}" if body_snippet else ""
        if status == 429:
            raise AGRRateLimitError(f"Rate limit exceeded (HTTP 429: {reason}){body_suffix}", status_code=429)
        if status in (502, 503, 504):
            raise AGRServiceUnavailableError(
                f"Upstream service unavailable (HTTP {status}: {reason}){body_suffix}",
                status_code=status,
            )
        raise AGRAPIError(f"{context} {status}: {reason}{body_suffix}", status_code=status)

    def _send_http_request(
        self,
        method: str,
        url: str,
        headers: Dict[str, str],
        json_body: Optional[Dict[str, Any]],
        error_prefix: str,
    ) -> requests.Response:
        """Execute a bounded, non-redirecting pooled HTTP request with sanitized error mapping."""
        connect_timeout, read_timeout = self._request_timeout()
        acquired = self._http_semaphore.acquire(timeout=connect_timeout)
        if not acquired:
            raise AGRTimeoutError(f"{error_prefix} timed out waiting for an available HTTP connection")
        try:
            session = self._get_http_session()
            try:
                return session.request(
                    method=method,
                    url=url,
                    headers=headers,
                    json=json_body,
                    timeout=(connect_timeout, read_timeout),
                    verify=self.config.verify_ssl,
                    allow_redirects=False,
                    auth=_NoNetrcAuth(),
                )
            except requests.RequestException as exc:
                if _is_timeout_exception(exc):
                    raise AGRTimeoutError(f"{error_prefix} timed out ({type(exc).__name__})") from None
                if isinstance(exc, requests.ConnectionError):
                    raise AGRConnectionError(f"{error_prefix} connection failed ({type(exc).__name__})") from None
                raise AGRAPIError(f"{error_prefix} failed ({type(exc).__name__})") from None
        finally:
            self._http_semaphore.release()

    def _make_request(
        self,
        method: str,
        endpoint: str,
        data: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Make a pooled HTTP request to the A-Team API with explicit timeouts."""
        url = f"{self.base_url}/{endpoint.lstrip('/')}"
        headers = self._get_headers()
        http_method = method.upper()

        response = self._send_http_request(
            method=http_method,
            url=url,
            headers=headers,
            json_body=(data or {}) if http_method != "GET" else None,
            error_prefix="Request",
        )

        if response.status_code != 200:
            self._raise_for_http_status(response, request_headers=headers)

        try:
            payload = response.json()
        except ValueError as exc:
            raise AGRValidationError(
                f"Invalid JSON response from API ({type(exc).__name__})",
                status_code=response.status_code,
            ) from None

        if not isinstance(payload, dict):
            raise AGRValidationError(
                f"Expected JSON object from API, got {type(payload).__name__}",
                status_code=response.status_code,
            )

        logger.debug("Request successful")
        return dict(payload)

    def _make_graphql_request(self, query: str) -> Dict[str, Any]:
        """Make a GraphQL request to the AGR Curation API."""
        graphql_base = self.base_url.replace("/api", "")
        url = f"{graphql_base}/graphql"

        headers = self._get_headers()
        headers["Content-Type"] = "application/json"

        response = self._send_http_request(
            method="POST",
            url=url,
            headers=headers,
            json_body={"query": query},
            error_prefix="GraphQL request",
        )

        if response.status_code != 200:
            self._raise_for_http_status(
                response,
                context="GraphQL HTTP error",
                include_body=True,
                request_headers=headers,
            )

        try:
            result = response.json()
        except ValueError as exc:
            raise AGRValidationError(
                f"Invalid JSON response from GraphQL ({type(exc).__name__})",
                status_code=response.status_code,
            ) from None

        if not isinstance(result, dict):
            raise AGRValidationError(
                f"Expected JSON object from GraphQL, got {type(result).__name__}",
                status_code=response.status_code,
            )

        if "errors" in result:
            error_messages = [err.get("message", str(err)) for err in result["errors"]]
            raise AGRAPIError(f"GraphQL errors: {'; '.join(error_messages)}")

        logger.debug("GraphQL request successful")
        return result.get("data", {})  # type: ignore[return-value,no-any-return]

    # Gene methods with data source routing
    def get_genes(
        self,
        data_provider: Optional[str] = None,
        taxon: Optional[str] = None,
        limit: int = 5000,
        page: int = 0,
        offset: Optional[int] = None,
        updated_after: Optional[Union[str, datetime]] = None,
        fields: Union[str, List[str], None] = None,
        include_obsolete: bool = False,
        data_source: Optional[Union[DataSource, str]] = None,
        so_terms: Optional[Sequence[str]] = None,
        **kwargs: Any,
    ) -> List[Gene]:
        """Get genes using the configured or specified data source.

        Args:
            data_provider: Filter by data provider abbreviation (API/GraphQL)
            taxon: Filter by taxon CURIE (e.g., 'NCBITaxon:6239' for C. elegans) (API/GraphQL/DB)
            limit: Number of results per page
            page: Page number (0-based, API/GraphQL only)
            offset: Number of results to skip (DB only)
            updated_after: Filter for entities updated after this date (API only)
            fields: Field specification (GraphQL only)
            include_obsolete: If False, filter out obsolete genes (default: False)
            data_source: Override default data source for this call
            so_terms: SO CURIEs to accept as gene types, defaulting to SO:0000704
                "gene" and its is_a descendants (DB only). ``GENE_LIKE_SO_TERM_CURIES``
                additionally covers pseudogene, gene_segment and
                heritable_phenotypic_marker, which are not under "gene" in SO. Genes
                with no gene type, and genes whose gene type is an obsolete SO term,
                are excluded. Pass an empty list to disable gene-type filtering and
                restore the pre-0.14 behaviour.
            **kwargs: Additional parameters for GraphQL

        Returns:
            List of Gene objects

        Note:
            - API can filter by both data_provider (MOD abbreviation) and taxon (species)
            - GraphQL/DB filter by taxon to get consistent results across data sources
            - For C. elegans: use taxon="NCBITaxon:6239" OR data_provider="WB"
            - When data_source is None, automatically tries db -> graphql -> api with fallback
            - so_terms applies to the DB source only; the API and GraphQL sources have no
              gene-type filter, so they still return non-gene sequence features
        """
        source = DataSource(data_source.lower()) if data_source else self.data_source

        # If no data source specified, use fallback mechanism
        if source is None:
            # Define functions for each data source (or None if not applicable)
            if taxon:  # Database requires taxon

                def db_func() -> List[Gene]:
                    return self._get_db_methods().get_genes_by_taxon(
                        taxon_curie=taxon,
                        limit=limit,
                        offset=offset,
                        include_obsolete=include_obsolete,
                        so_terms=so_terms,
                    )

            else:
                db_func = None  # type: ignore[assignment]

            def graphql_func() -> List[Gene]:
                return self._graphql_methods.get_genes(
                    fields=fields,
                    data_provider=data_provider,
                    taxon=taxon,
                    limit=limit,
                    page=page,
                    include_obsolete=include_obsolete,
                    **kwargs,
                )

            def api_func() -> List[Gene]:
                return self._api_methods.get_genes(
                    data_provider=data_provider,
                    taxon=taxon,
                    limit=limit,
                    page=page,
                    updated_after=updated_after,
                    include_obsolete=include_obsolete,
                    _apply_data_provider_filter=self._apply_data_provider_filter,
                    _apply_taxon_filter=self._apply_taxon_filter,
                    _apply_date_sorting=self._apply_date_sorting,
                    _filter_by_date=self._filter_by_date,
                )

            return self._execute_with_fallback(db_func, graphql_func, api_func, "get_genes")  # type: ignore[return-value,no-any-return]

        # Explicit data source specified - use that one
        if source == DataSource.GRAPHQL:
            return self._graphql_methods.get_genes(
                fields=fields,
                data_provider=data_provider,
                taxon=taxon,
                limit=limit,
                page=page,
                include_obsolete=include_obsolete,
                **kwargs,
            )
        elif source == DataSource.DATABASE:
            if not taxon:
                raise AGRAPIError("taxon parameter is required for database queries")
            return self._get_db_methods().get_genes_by_taxon(
                taxon_curie=taxon,
                limit=limit,
                offset=offset,
                include_obsolete=include_obsolete,
                so_terms=so_terms,
            )
        else:  # API
            return self._api_methods.get_genes(
                data_provider=data_provider,
                taxon=taxon,
                limit=limit,
                page=page,
                updated_after=updated_after,
                include_obsolete=include_obsolete,
                _apply_data_provider_filter=self._apply_data_provider_filter,
                _apply_taxon_filter=self._apply_taxon_filter,
                _apply_date_sorting=self._apply_date_sorting,
                _filter_by_date=self._filter_by_date,
            )

    def get_gene(
        self,
        gene_id: str,
        fields: Union[str, List[str], None] = None,
        data_source: Optional[Union[DataSource, str]] = None,
    ) -> Optional[Gene]:
        """Get a specific gene by ID.

        Args:
            gene_id: Gene curie or primary external ID
            fields: Field specification (GraphQL only)
            data_source: Override default data source

        Returns:
            Gene object or None if not found
        """
        source = DataSource(data_source.lower()) if data_source else self.data_source

        if source == DataSource.GRAPHQL:
            return self._graphql_methods.get_gene(gene_id, fields=fields)
        elif source == DataSource.DATABASE:
            raise AGRAPIError("Single gene lookup by ID not implemented for database source")
        else:  # API
            return self._api_methods.get_gene(gene_id)

    # Allele methods with data source routing
    def get_alleles(
        self,
        data_provider: Optional[str] = None,
        taxon: Optional[str] = None,
        limit: int = 5000,
        page: int = 0,
        offset: Optional[int] = None,
        updated_after: Optional[Union[str, datetime]] = None,
        transgenes_only: bool = False,
        wb_extraction_subset: bool = False,
        fields: Union[str, List[str], None] = None,
        data_source: Optional[Union[DataSource, str]] = None,
        **kwargs: Any,
    ) -> List[Allele]:
        """Get alleles using the configured or specified data source.

        Args:
            data_provider: Filter by data provider abbreviation
            taxon: Filter by taxon CURIE (GraphQL/DB)
            limit: Number of results per page
            page: Page number (0-based, API/GraphQL only)
            offset: Number of results to skip (DB only)
            updated_after: Filter for entities updated after this date (API only)
            transgenes_only: If True, return transgenes only (API only, WB only)
            wb_extraction_subset: If True, apply WB-specific filtering for allele extraction (DB only):
                - Only WB alleles (WB:WBVar prefix, excludes transgenes)
                - Excludes Million_mutation_project collection alleles
                - Excludes fallback WBVar symbols
                - Forces taxon to NCBITaxon:6239 (C. elegans)
            fields: Field specification (GraphQL only)
            data_source: Override default data source
            **kwargs: Additional parameters for GraphQL

        Returns:
            List of Allele objects

        Note:
            - When data_source is None, automatically tries db -> graphql -> api with fallback
        """
        if wb_extraction_subset:
            taxon = "NCBITaxon:6239"
        source = DataSource(data_source.lower()) if data_source else self.data_source

        # If no data source specified, use fallback mechanism
        if source is None:
            if taxon:  # Database requires taxon

                def db_func() -> List[Allele]:
                    return self._get_db_methods().get_alleles_by_taxon(
                        taxon_curie=taxon, limit=limit, offset=offset, wb_extraction_subset=wb_extraction_subset
                    )

            else:
                db_func = None  # type: ignore[assignment]

            def graphql_func() -> List[Allele]:
                return self._graphql_methods.get_alleles(
                    fields=fields, data_provider=data_provider, taxon=taxon, limit=limit, page=page, **kwargs
                )

            def api_func() -> List[Allele]:
                return self._api_methods.get_alleles(
                    data_provider=data_provider,
                    limit=limit,
                    page=page,
                    updated_after=updated_after,
                    transgenes_only=transgenes_only,
                    _apply_data_provider_filter=self._apply_data_provider_filter,
                    _apply_date_sorting=self._apply_date_sorting,
                    _filter_by_date=self._filter_by_date,
                )

            return self._execute_with_fallback(db_func, graphql_func, api_func, "get_alleles")  # type: ignore[return-value,no-any-return]

        # Explicit data source specified - use that one
        if source == DataSource.GRAPHQL:
            return self._graphql_methods.get_alleles(
                fields=fields, data_provider=data_provider, taxon=taxon, limit=limit, page=page, **kwargs
            )
        elif source == DataSource.DATABASE:
            if not taxon:
                raise AGRAPIError("taxon parameter is required for database queries")
            db_methods = self._get_db_methods()
            return db_methods.get_alleles_by_taxon(
                taxon_curie=taxon, limit=limit, offset=offset, wb_extraction_subset=wb_extraction_subset
            )
        else:  # API
            return self._api_methods.get_alleles(
                data_provider=data_provider,
                limit=limit,
                page=page,
                updated_after=updated_after,
                transgenes_only=transgenes_only,
                _apply_data_provider_filter=self._apply_data_provider_filter,
                _apply_date_sorting=self._apply_date_sorting,
                _filter_by_date=self._filter_by_date,
            )

    def get_allele(self, allele_id: str, data_source: Optional[Union[DataSource, str]] = None) -> Optional[Allele]:
        """Get a specific allele by ID.

        Args:
            allele_id: Allele curie or primary external ID
            data_source: Override default data source

        Returns:
            Allele object or None if not found
        """
        source = DataSource(data_source.lower()) if data_source else self.data_source

        if source == DataSource.DATABASE:
            return self._get_db_methods().get_allele(allele_id=allele_id)
        else:  # API (GraphQL doesn't have single allele by ID)
            return self._api_methods.get_allele(allele_id)

    # Species/Taxon methods (API only)
    def get_species(
        self, limit: int = 100, page: int = 0, updated_after: Optional[Union[str, datetime]] = None
    ) -> List[NCBITaxonTerm]:
        """Get species data from A-Team API using NCBITaxonTerm endpoint."""
        return self._api_methods.get_species(
            limit=limit,
            page=page,
            updated_after=updated_after,
            _apply_date_sorting=self._apply_date_sorting,
            _filter_by_date=self._filter_by_date,
        )

    # Resource descriptor methods (API only)
    def get_resource_descriptors(self) -> List[Dict[str, Any]]:
        """Fetch all public resource descriptors from the A-Team curation API.

        Returns the full field set (prefix, name, synonyms, idPattern, idExample,
        defaultUrlTemplate, resourcePages) as raw dicts.
        """
        return self._api_methods.find_resource_descriptors_for_public()

    def get_ncbi_taxon_terms(
        self, limit: int = 100, page: int = 0, updated_after: Optional[Union[str, datetime]] = None
    ) -> List[NCBITaxonTerm]:
        """Get NCBI Taxon terms from A-Team API."""
        return self._api_methods.get_ncbi_taxon_terms(
            limit=limit,
            page=page,
            updated_after=updated_after,
            _apply_date_sorting=self._apply_date_sorting,
            _filter_by_date=self._filter_by_date,
        )

    def get_ncbi_taxon_term(self, taxon_id: str) -> Optional[NCBITaxonTerm]:
        """Get a specific NCBI Taxon term by ID."""
        return self._api_methods.get_ncbi_taxon_term(taxon_id)

    def get_or_create_species(self, taxon_id: str) -> NCBITaxonTerm:
        """Get or create a species (NCBITaxonTerm) in the A-Team system.

        Returns the existing taxon if it already exists, or auto-imports
        it from NCBI if it doesn't.

        Args:
            taxon_id: Numeric NCBI Taxon ID (e.g., '6239') or full CURIE
                      (e.g., 'NCBITaxon:6239')

        Returns:
            NCBITaxonTerm object (existing or newly imported)

        Raises:
            AGRAPIError: If the taxon could not be retrieved or imported

        Example:
            client = AGRCurationAPIClient()
            species = client.get_or_create_species('6239')
            print(f"{species.curie}: {species.name}")
            # NCBITaxon:6239: Caenorhabditis elegans
        """
        return self._api_methods.get_or_create_species(taxon_id)

    # Ontology methods (API only)
    def get_ontology_root_nodes(self, node_type: str) -> List[OntologyTerm]:
        """Get ontology root nodes."""
        return self._api_methods.get_ontology_root_nodes(node_type)

    def get_ontology_node_children(self, node_curie: str, node_type: str) -> List[OntologyTerm]:
        """Get children of an ontology node."""
        return self._api_methods.get_ontology_node_children(node_curie, node_type)

    def get_ontology_term(self, curie: str) -> Optional[OntologyTermResult]:
        """Get a specific ontology term by CURIE from the database.

        Args:
            curie: Ontology term CURIE (e.g., 'GO:0008150', 'WBbt:0005062', 'DOID:4')

        Returns:
            OntologyTermResult object or None if not found

        Example:
            term = client.get_ontology_term('GO:0008150')
            if term:
                print(f"{term.curie}: {term.name}")
                print(f"Synonyms: {', '.join(term.synonyms)}")
        """
        return self._get_db_methods().get_ontology_term(curie)

    def get_ontology_terms(self, curies: List[str]) -> Dict[str, Optional[OntologyTermResult]]:
        """Get multiple ontology terms by their CURIEs from the database.

        This performs a bulk lookup by CURIEs with synonym aggregation. More efficient
        than calling get_ontology_term multiple times as it uses a single SQL query.

        Args:
            curies: List of ontology term CURIEs (e.g., ['GO:0008150', 'GO:0003674'])

        Returns:
            Dictionary mapping CURIEs to OntologyTermResult objects (or None if not found)

        Example:
            terms = client.get_ontology_terms(['GO:0008150', 'GO:0003674'])
            for curie, term in terms.items():
                if term:
                    print(f"{curie}: {term.name}")
                else:
                    print(f"{curie}: Not found")
        """
        return self._get_db_methods().get_ontology_terms(curies)

    def search_ontology_terms(
        self,
        term: str,
        ontology_type: str,
        exact_match: bool = False,
        include_synonyms: bool = True,
        limit: int = 20,
    ) -> List[OntologyTermResult]:
        """Search curation database ontology terms by name and synonym."""
        return self._get_db_methods().search_ontology_terms(
            term=term,
            ontology_type=ontology_type,
            exact_match=exact_match,
            include_synonyms=include_synonyms,
            limit=limit,
        )

    def search_anatomy_terms(
        self,
        term: str,
        data_provider: str,
        exact_match: bool = False,
        include_synonyms: bool = True,
        limit: int = 20,
    ) -> List[OntologyTermResult]:
        """Search anatomy ontology terms with data-provider/MOD filtering."""
        return self._get_db_methods().search_anatomy_terms(
            term=term,
            data_provider=data_provider,
            exact_match=exact_match,
            include_synonyms=include_synonyms,
            limit=limit,
        )

    def search_life_stage_terms(
        self,
        term: str,
        data_provider: str,
        exact_match: bool = False,
        include_synonyms: bool = True,
        limit: int = 20,
    ) -> List[OntologyTermResult]:
        """Search life-stage ontology terms with data-provider/MOD filtering."""
        return self._get_db_methods().search_life_stage_terms(
            term=term,
            data_provider=data_provider,
            exact_match=exact_match,
            include_synonyms=include_synonyms,
            limit=limit,
        )

    def search_go_terms(
        self,
        term: str,
        go_aspect: Optional[str] = None,
        exact_match: bool = False,
        include_synonyms: bool = True,
        limit: int = 20,
    ) -> List[OntologyTermResult]:
        """Search Gene Ontology terms with optional aspect filtering."""
        return self._get_db_methods().search_go_terms(
            term=term,
            go_aspect=go_aspect,
            exact_match=exact_match,
            include_synonyms=include_synonyms,
            limit=limit,
        )

    def search_disease_terms(
        self, term: str, exact_match: bool = False, include_synonyms: bool = True, limit: int = 20
    ) -> List[OntologyTermResult]:
        """Search Disease Ontology terms."""
        return self._get_db_methods().search_disease_terms(
            term=term, exact_match=exact_match, include_synonyms=include_synonyms, limit=limit
        )

    def search_phenotype_terms(
        self,
        term: str,
        organism: Optional[str] = None,
        exact_match: bool = False,
        include_synonyms: bool = True,
        limit: int = 20,
    ) -> List[OntologyTermResult]:
        """Search phenotype ontology terms with optional organism/MOD filtering."""
        return self._get_db_methods().search_phenotype_terms(
            term=term,
            organism=organism,
            exact_match=exact_match,
            include_synonyms=include_synonyms,
            limit=limit,
        )

    def search_chemical_terms(
        self, term: str, exact_match: bool = False, include_synonyms: bool = True, limit: int = 20
    ) -> List[OntologyTermResult]:
        """Search ChEBI ontology terms."""
        return self._get_db_methods().search_chemical_terms(
            term=term, exact_match=exact_match, include_synonyms=include_synonyms, limit=limit
        )

    def search_evidence_terms(
        self, term: str, exact_match: bool = False, include_synonyms: bool = True, limit: int = 20
    ) -> List[OntologyTermResult]:
        """Search ECO evidence terms."""
        return self._get_db_methods().search_evidence_terms(
            term=term, exact_match=exact_match, include_synonyms=include_synonyms, limit=limit
        )

    def search_taxon_terms(
        self, term: str, exact_match: bool = False, include_synonyms: bool = True, limit: int = 20
    ) -> List[OntologyTermResult]:
        """Search NCBI Taxonomy terms."""
        return self._get_db_methods().search_taxon_terms(
            term=term, exact_match=exact_match, include_synonyms=include_synonyms, limit=limit
        )

    def search_sequence_terms(
        self, term: str, exact_match: bool = False, include_synonyms: bool = True, limit: int = 20
    ) -> List[OntologyTermResult]:
        """Search Sequence Ontology terms."""
        return self._get_db_methods().search_sequence_terms(
            term=term, exact_match=exact_match, include_synonyms=include_synonyms, limit=limit
        )

    # Expression annotation methods with data source routing
    def get_expression_annotations(
        self,
        data_provider: Optional[str] = None,
        taxon: Optional[str] = None,
        limit: int = 5000,
        page: int = 0,
        updated_after: Optional[Union[str, datetime]] = None,
        data_source: Optional[Union[DataSource, str]] = None,
    ) -> Union[List[ExpressionAnnotation], List[Dict[str, str]]]:
        """Get expression annotations using the configured or specified data source.

        Args:
            data_provider: Filter by data provider abbreviation (API only)
            taxon: Filter by taxon CURIE (DB only, e.g., 'NCBITaxon:6239')
            limit: Number of results per page (API only)
            page: Page number (0-based, API only)
            updated_after: Filter for entities updated after this date (API only)
            data_source: Override default data source

        Returns:
            List of ExpressionAnnotation objects (API) or List of dictionaries (DB)
            DB format: {"gene_id": str, "gene_symbol": str, "anatomy_id": str}

        Note:
            - When data_source is None, automatically tries db -> api with fallback
            - GraphQL does not support expression annotations
        """
        source = DataSource(data_source.lower()) if data_source else self.data_source

        # If no data source specified, use fallback mechanism
        if source is None:
            if taxon:  # Database requires taxon

                def db_func() -> List[Dict[str, str]]:
                    return self._get_db_methods().get_expression_annotations(taxon_curie=taxon)

            else:
                db_func = None  # type: ignore[assignment]

            if data_provider:  # API requires data_provider

                def api_func() -> List[ExpressionAnnotation]:
                    return self._api_methods.get_expression_annotations(
                        data_provider=data_provider,
                        limit=limit,
                        page=page,
                        updated_after=updated_after,
                        _apply_data_provider_filter=self._apply_data_provider_filter,
                        _apply_date_sorting=self._apply_date_sorting,
                        _filter_by_date=self._filter_by_date,
                    )

            else:
                api_func = None  # type: ignore[assignment]

            return self._execute_with_fallback(db_func, None, api_func, "get_expression_annotations")  # type: ignore[return-value,no-any-return]

        # Explicit data source specified - use that one
        if source == DataSource.DATABASE:
            if not taxon:
                raise AGRAPIError("taxon parameter is required for database queries")
            return self._get_db_methods().get_expression_annotations(taxon_curie=taxon)
        else:  # API (GraphQL doesn't support expression annotations)
            if not data_provider:
                raise AGRAPIError("data_provider parameter is required for API queries")
            return self._api_methods.get_expression_annotations(
                data_provider=data_provider,
                limit=limit,
                page=page,
                updated_after=updated_after,
                _apply_data_provider_filter=self._apply_data_provider_filter,
                _apply_date_sorting=self._apply_date_sorting,
                _filter_by_date=self._filter_by_date,
            )

    # AGM methods (API only)
    def get_agms(
        self,
        data_provider: Optional[str] = None,
        subtype: Optional[str] = None,
        limit: int = 5000,
        page: int = 0,
        updated_after: Optional[Union[str, datetime]] = None,
    ) -> List[AffectedGenomicModel]:
        """Get Affected Genomic Models (AGMs) from A-Team API."""
        return self._api_methods.get_agms(
            data_provider=data_provider,
            subtype=subtype,
            limit=limit,
            page=page,
            updated_after=updated_after,
            _apply_data_provider_filter=self._apply_data_provider_filter,
            _apply_date_sorting=self._apply_date_sorting,
            _filter_by_date=self._filter_by_date,
        )

    def get_agm(self, agm_id: str) -> Optional[AffectedGenomicModel]:
        """Get a specific AGM by ID."""
        return self._api_methods.get_agm(agm_id)

    def get_fish_models(
        self, limit: int = 5000, page: int = 0, updated_after: Optional[Union[str, datetime]] = None
    ) -> List[AffectedGenomicModel]:
        """Get zebrafish AGMs from A-Team API."""
        return self._api_methods.get_fish_models(
            limit=limit,
            page=page,
            updated_after=updated_after,
            _apply_data_provider_filter=self._apply_data_provider_filter,
            _apply_date_sorting=self._apply_date_sorting,
            _filter_by_date=self._filter_by_date,
        )

    # Search methods (API only)
    def search_entities(
        self,
        entity_type: str,
        search_filters: Dict[str, Any],
        limit: int = 5000,
        page: int = 0,
        updated_after: Optional[Union[str, datetime]] = None,
    ) -> APIResponse:
        """Generic search method for any entity type."""
        return self._api_methods.search_entities(
            entity_type=entity_type,
            search_filters=search_filters,
            limit=limit,
            page=page,
            updated_after=updated_after,
            _apply_date_sorting=self._apply_date_sorting,
        )

    # Ontology relationship methods (DB only)
    def get_ontology_pairs(self, curie_prefix: str) -> List[Dict[str, Any]]:
        """Get ontology term parent-child relationships from the database.

        Args:
            curie_prefix: Ontology CURIE prefix (e.g., 'DOID', 'GO')

        Returns:
            List of dictionaries containing parent-child ontology term relationships.
            Each dict contains: parent_curie, parent_name, parent_type, parent_is_obsolete,
            child_curie, child_name, child_type, child_is_obsolete, rel_type

        Example:
            pairs = client.get_ontology_pairs('DOID')
        """
        return self._get_db_methods().get_ontology_pairs(curie_prefix=curie_prefix)

    # Data provider methods (DB only)
    def get_data_providers(self) -> List[tuple]:
        """Get data providers from the database.

        Returns:
            List of tuples containing (species_display_name, taxon_curie)

        Example:
            providers = client.get_data_providers()
            # [('Caenorhabditis elegans', 'NCBITaxon:6239'), ...]
        """
        return self._get_db_methods().get_data_providers()

    def get_reference(self, identifier: str, include_obsolete: bool = False) -> Optional[ReferenceResult]:
        """Get a curation database reference by AGRKB CURIE, PMID, DOI, MOD ID, or short citation."""
        return self._get_db_methods().get_reference(identifier=identifier, include_obsolete=include_obsolete)

    def search_allele_gene_associations(
        self,
        allele_identifier: str,
        gene_identifier: str,
        include_obsolete: bool = False,
        limit: int = 20,
    ) -> List[AlleleGeneAssociationResult]:
        """Find existing allele-gene associations by exact validated identifiers."""
        return self._get_db_methods().search_allele_gene_associations(
            allele_identifier=allele_identifier,
            gene_identifier=gene_identifier,
            include_obsolete=include_obsolete,
            limit=limit,
        )

    def search_references(
        self,
        query: str,
        exact_match: bool = False,
        include_obsolete: bool = False,
        limit: int = 20,
    ) -> List[ReferenceResult]:
        """Search curation database references by AGRKB CURIE, cross reference, or short citation."""
        return self._get_db_methods().search_references(
            query=query,
            exact_match=exact_match,
            include_obsolete=include_obsolete,
            limit=limit,
        )

    def get_literature_reference(self, identifier: str) -> Optional[ReferenceResult]:
        """Get a literature database reference by AGRKB CURIE, PMID, DOI, MOD ID, or title."""
        return self._get_db_methods().get_literature_reference(identifier=identifier)

    def search_literature_references(
        self,
        query: str,
        exact_match: bool = False,
        limit: int = 20,
    ) -> List[ReferenceResult]:
        """Search literature database references by AGRKB CURIE, cross reference, or title."""
        return self._get_db_methods().search_literature_references(
            query=query,
            exact_match=exact_match,
            limit=limit,
        )

    def get_vocabulary_term(
        self,
        vocabulary: str,
        term: str,
        include_obsolete: bool = False,
    ) -> Optional[VocabularyTermResult]:
        """Get a curation database vocabulary term by vocabulary and name/abbreviation/synonym."""
        return self._get_db_methods().get_vocabulary_term(
            vocabulary=vocabulary,
            term=term,
            include_obsolete=include_obsolete,
        )

    def search_vocabulary_terms(
        self,
        term: Optional[str] = None,
        vocabulary: Optional[str] = None,
        exact_match: bool = False,
        include_synonyms: bool = True,
        include_obsolete: bool = False,
        limit: int = 20,
    ) -> List[VocabularyTermResult]:
        """Search curation database vocabulary terms."""
        return self._get_db_methods().search_vocabulary_terms(
            term=term,
            vocabulary=vocabulary,
            exact_match=exact_match,
            include_synonyms=include_synonyms,
            include_obsolete=include_obsolete,
            limit=limit,
        )

    # Disease annotation methods (DB only)
    def get_disease_annotations(self, taxon: str) -> List[Dict[str, str]]:
        """Get disease annotations from the database.

        This retrieves disease annotations from multiple sources:
        - Direct: gene -> DO term (via genediseaseannotation)
        - Indirect from allele: gene from inferredgene_id or asserted genes
        - Indirect from AGM: gene from inferredgene_id or asserted genes
        - Disease via orthology: gene -> DO term via human orthologs

        Args:
            taxon: NCBI Taxon CURIE (e.g., 'NCBITaxon:6239' for C. elegans)

        Returns:
            List of dictionaries containing:
            {"gene_id": str, "gene_symbol": str, "do_id": str, "relationship_type": str}

        Example:
            annotations = client.get_disease_annotations(taxon='NCBITaxon:6239')
        """
        return self._get_db_methods().get_disease_annotations(taxon_curie=taxon)

    # Ortholog methods (DB only)
    def get_best_human_orthologs_for_taxon(self, taxon: str) -> Dict[str, tuple]:
        """Get the best human orthologs for all genes from a given species.

        Args:
            taxon: The taxon CURIE of the species (e.g., 'NCBITaxon:6239' for C. elegans)

        Returns:
            Dictionary mapping each gene ID to a tuple:
            (list of best human orthologs, bool indicating if any orthologs were excluded)
            Each ortholog is represented as a list: [ortholog_id, ortholog_symbol, ortholog_full_name]

        Example:
            orthologs = client.get_best_human_orthologs_for_taxon('NCBITaxon:6239')
            # {'WBGene00000001': ([['HGNC:123', 'GENE1', 'Gene 1 full name']], False), ...}
        """
        return self._get_db_methods().get_best_human_orthologs_for_taxon(taxon_curie=taxon)

    # Entity mapping methods (DB only, from agr_literature_service)
    def map_entity_names_to_curies(self, entity_type: str, entity_names: List[str], taxon: str) -> List[Dict[str, Any]]:
        """Map entity names to their CURIEs.

        Args:
            entity_type: Type of entity ('gene', 'allele', 'agm', 'construct', 'targeting reagent')
            entity_names: List of entity names/symbols to search for
            taxon: NCBI Taxon CURIE (e.g., 'NCBITaxon:6239')

        Returns:
            List of dictionaries with entity_curie, is_obsolete, entity (name) keys

        Example:
            results = client.map_entity_names_to_curies('gene', ['ACT1', 'CDC42'], 'NCBITaxon:559292')
        """
        return self._get_db_methods().map_entity_names_to_curies(
            entity_type=entity_type, entity_names=entity_names, taxon_curie=taxon
        )

    def map_entity_curies_to_info(self, entity_type: str, entity_curies: List[str]) -> List[Dict[str, Any]]:
        """Map entity CURIEs to their basic information.

        Args:
            entity_type: Type of entity ('gene', 'allele', 'agm', 'construct', 'targeting reagent')
            entity_curies: List of entity CURIEs to look up

        Returns:
            List of dictionaries with entity_curie, is_obsolete keys

        Example:
            results = client.map_entity_curies_to_info('gene', ['SGD:S000000001', 'SGD:S000000002'])
        """
        return self._get_db_methods().map_entity_curies_to_info(entity_type=entity_type, entity_curies=entity_curies)

    def map_curies_to_names(self, category: str, curies: List[str]) -> Dict[str, str]:
        """Map entity CURIEs to their display names.

        Args:
            category: Category of entity ('gene', 'allele', 'construct', 'agm', 'species', etc.)
            curies: List of CURIEs to map

        Returns:
            Dictionary mapping CURIE to display name

        Example:
            mapping = client.map_curies_to_names('gene', ['SGD:S000000001'])
            # {'SGD:S000000001': 'ACT1'}
        """
        return self._get_db_methods().map_curies_to_names(category=category, curies=curies)

    # ATP/Topic ontology methods (DB only, from agr_literature_service)
    def search_atp_topics(
        self, topic: Optional[str] = None, mod_abbr: Optional[str] = None, limit: int = 10
    ) -> List[Dict[str, str]]:
        """Search ATP ontology for topics.

        Args:
            topic: Topic name to search for (partial match, case-insensitive)
            mod_abbr: MOD abbreviation to filter by (e.g., 'WB', 'SGD')
            limit: Maximum number of results to return

        Returns:
            List of dictionaries with curie and name keys

        Example:
            topics = client.search_atp_topics(topic='development', mod_abbr='WB')
        """
        return self._get_db_methods().search_atp_topics(topic=topic, mod_abbr=mod_abbr, limit=limit)

    def filter_atp_by_mod_subset(self, curies: List[str], mod_abbr: str) -> List[str]:
        """Filter ATP curies to only those in a MOD's subset.

        Args:
            curies: List of ATP CURIEs to filter
            mod_abbr: MOD abbreviation (e.g., 'FB', 'WB')

        Returns:
            List of CURIEs from the input that are in the MOD's subset
        """
        return self._get_db_methods().filter_atp_by_mod_subset(curies=curies, mod_abbr=mod_abbr)

    def get_atp_descendants(self, ancestor_curie: str, direct_children_only: bool = False) -> List[Dict[str, str]]:
        """Get descendants of an ATP ontology term.

        Args:
            ancestor_curie: ATP CURIE (e.g., 'ATP:0000002')
            direct_children_only: If True, return only direct children (distance=1).
                                  If False (default), return all descendants (transitive).

        Returns:
            List of dictionaries with curie and name keys

        Example:
            # Get all descendants (transitive)
            descendants = client.get_atp_descendants('ATP:0000002')

            # Get only direct children
            children = client.get_atp_descendants('ATP:0000002', direct_children_only=True)
        """
        return self._get_db_methods().get_atp_descendants(
            ancestor_curie=ancestor_curie, direct_children_only=direct_children_only
        )

    def search_ontology_ancestors_or_descendants(self, ontology_node: str, direction: str = "descendants") -> List[str]:
        """Get ancestors or descendants of an ontology node.

        Args:
            ontology_node: Ontology term CURIE
            direction: 'ancestors' or 'descendants'

        Returns:
            List of CURIEs

        Example:
            desc = client.search_ontology_ancestors_or_descendants('GO:0008150', 'descendants')
        """
        return self._get_db_methods().get_ontology_ancestors_or_descendants(
            ontology_node=ontology_node, direction=direction
        )

    # Species search methods (DB only, from agr_literature_service)
    def search_species(
        self,
        species: str,
        limit: int = 10,
        exclude_obsolete: bool = False,
        order_by: Optional[str] = None,
    ) -> List[Dict[str, str]]:
        """Search for species by name or CURIE.

        Args:
            species: Species name or CURIE prefix to search for
            limit: Maximum number of results
            exclude_obsolete: Leave out obsolete taxa (default: False)
            order_by: None (default, database order), 'curie' or 'name' (case-insensitive
                alphabetical); it also decides which results are kept at the limit

        Returns:
            List of dictionaries with curie and name keys

        Example:
            results = client.search_species('elegans')
        """
        return self._get_db_methods().search_species(
            species=species, limit=limit, exclude_obsolete=exclude_obsolete, order_by=order_by
        )
