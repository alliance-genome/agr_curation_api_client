"""Unit tests for pooled REST transport, auth modes, typed autocomplete, and exact verification."""

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from typing import Any, List, Optional
from unittest.mock import MagicMock, patch

import pytest
import requests
from urllib3.exceptions import ReadTimeoutError as Urllib3ReadTimeoutError

from agr_curation_api import (
    AGRCurationAPIClient,
    AGRAPIError,
    AGRAuthenticationError,
    AGRConnectionError,
    AGRRateLimitError,
    AGRServiceUnavailableError,
    AGRTimeoutError,
    AGRValidationError,
    APIConfig,
    APIMethods,
    AutocompleteHit,
    DatabaseConfig,
    DatabaseMethods,
    ExactEntityRecord,
    ExactOntologyTermRecord,
    LiteratureESConfig,
)
from agr_curation_api.client import _NoNetrcAuth, _RejectAllCookiesPolicy


def _mock_response(
    status_code: int = 200,
    payload: Any = None,
    reason: str = "OK",
    text: str = "",
    json_error: Optional[Exception] = None,
) -> MagicMock:
    resp = MagicMock(spec=requests.Response)
    resp.status_code = status_code
    resp.reason = reason
    resp.text = text
    if json_error is not None:
        resp.json.side_effect = json_error
    else:
        resp.json.return_value = payload if payload is not None else {}
    return resp


class TestPooledTransportAndAuth:
    def test_api_token_mode_sends_apitoken_header_and_skips_cognito(self) -> None:
        config = APIConfig(
            base_url="https://alpha-curation.alliancegenome.org/api",
            auth_token="secret-api-token",
            auth_mode="api_token",
            connect_timeout=timedelta(milliseconds=500),
            timeout=timedelta(milliseconds=1500),
            pool_connections=4,
            pool_maxsize=6,
        )
        with patch("agr_curation_api.client.get_authentication_token") as mock_cognito:
            client = AGRCurationAPIClient(config=config)
            session = client._get_http_session()
            adapter = session.get_adapter("https://alpha-curation.alliancegenome.org")
            assert adapter.max_retries.total == 0
            assert adapter._pool_connections == 4
            assert adapter._pool_maxsize == 6

            with patch.object(session, "request", return_value=_mock_response(payload={"results": []})) as mock_req:
                res = client._make_request("POST", "doterm/search?limit=5&page=0", {"searchFilters": {}})
                assert res == {"results": []}
                mock_cognito.assert_not_called()
                call_kwargs = mock_req.call_args.kwargs
                assert call_kwargs["headers"]["Authorization"] == "APIToken secret-api-token"
                assert call_kwargs["timeout"] == (0.5, 1.5)
                assert call_kwargs["verify"] is True

            with patch.object(session, "close") as mock_close:
                client.close()
                mock_close.assert_called_once()

    def test_bearer_token_provider_refreshes_per_request(self) -> None:
        tokens = iter(["tok-1", "tok-2"])
        client = AGRCurationAPIClient(
            config=APIConfig(base_url="https://curation.alliancegenome.org/api"),
            token_provider=lambda: next(tokens),
        )
        session = client._get_http_session()
        with patch.object(session, "request", return_value=_mock_response(payload={"ok": True})) as mock_req:
            client._make_request("GET", "species")
            client._make_request("GET", "species")
            auth_headers = [call.kwargs["headers"]["Authorization"] for call in mock_req.call_args_list]
            assert auth_headers == ["Bearer tok-1", "Bearer tok-2"]
        client.close()

    def test_lazy_cognito_auth_retries_after_transient_failure_and_caches_on_success(self) -> None:
        client = AGRCurationAPIClient(config=APIConfig(base_url="https://curation.alliancegenome.org/api"))
        with patch(
            "agr_curation_api.client.get_authentication_token",
            side_effect=[
                RuntimeError("transient cognito outage"),
                "   ",
                "bad\r\ntoken",
                "recovered-jwt-token",
            ],
        ) as mock_get:
            assert client._get_auth_token() is None
            with pytest.raises(AGRAuthenticationError):
                client._get_auth_token()
            with pytest.raises(AGRAuthenticationError):
                client._get_auth_token()
            assert client._get_auth_token() == "recovered-jwt-token"
            # Cached after first valid retrieval
            assert client._get_auth_token() == "recovered-jwt-token"
            assert mock_get.call_count == 4
        client.close()

    def test_graphql_http_error_includes_truncated_body_and_redacts_credentials(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        sentinel_tok = "synthetic-bearer-credential-9911"
        sentinel_hdr = "custom  header-secret-7744"
        client = AGRCurationAPIClient(
            config=APIConfig(
                auth_token=sentinel_tok,
                auth_mode="bearer",
                headers={"X-Custom-Key": sentinel_hdr},
            )
        )
        session = client._get_http_session()

        long_body = (
            f'GraphQL syntax error: rejected Bearer {sentinel_tok} '
            f'and Authorization: Basic basic-secret-marker '
            f'and {{"Authorization": "json-opaque-secret"}} '
            f'and Authorization: APIToken leaked-other-token and {sentinel_hdr} '
            + ("x" * 700)
        )
        for status, exc_type in [
            (400, AGRAPIError),
            (429, AGRRateLimitError),
            (500, AGRAPIError),
            (502, AGRServiceUnavailableError),
        ]:
            with patch.object(
                session,
                "request",
                return_value=_mock_response(
                    status_code=status,
                    reason=f"Rejected Bearer {sentinel_tok}",
                    text=long_body,
                ),
            ):
                with pytest.raises(exc_type) as exc_info:
                    client._make_graphql_request("{ bad }")
                msg = str(exc_info.value)
                assert "GraphQL syntax error:" in msg
                assert "[REDACTED]" in msg
                assert sentinel_tok not in msg
                assert sentinel_hdr not in msg
                assert "custom header-secret-7744" not in msg
                assert "basic-secret-marker" not in msg
                assert "json-opaque-secret" not in msg
                assert "leaked-other-token" not in msg
                assert msg.endswith("...")
                assert len(msg) < 620

        # Fallback debug logging also never receives reflected credentials
        with caplog.at_level("DEBUG", logger="agr_curation_api.client"):
            with patch.object(
                session,
                "request",
                return_value=_mock_response(
                    status_code=500,
                    reason=f"Rejected Bearer {sentinel_tok}",
                    text=long_body,
                ),
            ):
                with pytest.raises(AGRAPIError):
                    client._execute_with_fallback(
                        db_func=None,
                        graphql_func=lambda: client._make_graphql_request("{ bad }"),
                        api_func=None,
                        method_name="test_gql_fallback",
                    )
        assert sentinel_tok not in caplog.text
        assert sentinel_hdr not in caplog.text
        assert "custom header-secret-7744" not in caplog.text
        assert "basic-secret-marker" not in caplog.text
        assert "json-opaque-secret" not in caplog.text
        assert "leaked-other-token" not in caplog.text

        # 401/403 remain sanitized without echoing upstream response body
        with patch.object(
            session,
            "request",
            return_value=_mock_response(status_code=401, reason="Unauthorized", text="sensitive upstream detail"),
        ):
            with pytest.raises(AGRAuthenticationError) as auth_exc:
                client._make_graphql_request("{ ok }")
            assert "sensitive upstream detail" not in str(auth_exc.value)
        client.close()

    @pytest.mark.parametrize(
        "status,exc_type",
        [
            (401, AGRAuthenticationError),
            (403, AGRAuthenticationError),
            (429, AGRRateLimitError),
            (502, AGRServiceUnavailableError),
            (503, AGRServiceUnavailableError),
            (504, AGRServiceUnavailableError),
            (500, AGRAPIError),
        ],
    )
    def test_http_status_maps_to_typed_exceptions(self, status: int, exc_type: type) -> None:
        client = AGRCurationAPIClient(config=APIConfig(auth_token="tok", auth_mode="api_token"))
        session = client._get_http_session()
        with patch.object(session, "request", return_value=_mock_response(status_code=status, reason="Err")):
            with pytest.raises(exc_type) as exc_info:
                client._make_request("POST", "doterm/search", {})
            assert exc_info.value.status_code == status
        client.close()

    def test_network_and_json_errors_map_to_typed_exceptions(self) -> None:
        client = AGRCurationAPIClient(config=APIConfig(auth_token="tok", auth_mode="api_token"))
        session = client._get_http_session()
        with patch.object(session, "request", side_effect=requests.Timeout("slow")):
            with pytest.raises(AGRTimeoutError):
                client._make_request("POST", "doterm/search", {})
        with patch.object(session, "request", side_effect=requests.ConnectionError("refused")):
            with pytest.raises(AGRConnectionError):
                client._make_request("POST", "doterm/search", {})
        with patch.object(session, "request", return_value=_mock_response(json_error=ValueError("bad json"))):
            with pytest.raises(AGRValidationError):
                client._make_request("POST", "doterm/search", {})
        client.close()

    def test_caller_owned_db_engine_is_not_disposed_on_close(self) -> None:
        mock_engine = MagicMock()
        with AGRCurationAPIClient(
            config=APIConfig(auth_token="tok", auth_mode="api_token"),
            db_engine=mock_engine,
        ) as client:
            _ = client.db
        mock_engine.dispose.assert_not_called()

    def test_token_redaction_and_control_char_rejection(self) -> None:
        sentinel = "super-secret-token-value-12345"
        config = APIConfig(
            auth_token=f"{sentinel}\r\nX-Injected: bad",
            auth_mode="api_token",
            headers={"X-Secret": "header-secret-999"},
        )
        config_repr = repr(config)
        assert sentinel not in config_repr
        assert "header-secret-999" not in config_repr

        client = AGRCurationAPIClient(config=config)
        with pytest.raises(AGRAuthenticationError) as exc_info:
            client._make_request("GET", "species")
        assert sentinel not in str(exc_info.value)
        assert exc_info.value.__cause__ is None
        client.close()

    def test_token_provider_exception_is_sanitized_to_auth_error(self) -> None:
        sentinel = "secret-provider-credential-98765"

        def _failing_provider() -> str:
            raise RuntimeError(f"upstream failed using {sentinel}")

        client = AGRCurationAPIClient(
            config=APIConfig(base_url="https://curation.alliancegenome.org/api"),
            token_provider=_failing_provider,
        )
        with pytest.raises(AGRAuthenticationError) as exc_info:
            client._make_request("GET", "species")
        assert sentinel not in str(exc_info.value)
        assert "RuntimeError" in str(exc_info.value)
        assert exc_info.value.__cause__ is None
        client.close()

    def test_pooled_session_hardening_no_cookies_no_redirects_no_netrc(self) -> None:
        client = AGRCurationAPIClient(config=APIConfig(auth_token="tok", auth_mode="api_token"))
        session = client._get_http_session()
        assert isinstance(session.cookies.get_policy(), _RejectAllCookiesPolicy)
        assert session.cookies.get_policy().set_ok(MagicMock(), MagicMock()) is False

        with patch.object(session, "request", return_value=_mock_response(payload={"ok": True})) as mock_req:
            client._make_request("POST", "doterm/search", {})
            assert mock_req.call_args.kwargs["allow_redirects"] is False
            assert isinstance(mock_req.call_args.kwargs["auth"], _NoNetrcAuth)
        client.close()

    def test_pool_semaphore_saturation_raises_timeout_error(self) -> None:
        client = AGRCurationAPIClient(
            config=APIConfig(
                auth_token="tok",
                auth_mode="api_token",
                pool_maxsize=1,
                connect_timeout=timedelta(milliseconds=50),
                timeout=timedelta(milliseconds=50),
            )
        )
        session = client._get_http_session()
        entered = threading.Event()
        release = threading.Event()

        def _slow_request(*args: Any, **kwargs: Any) -> MagicMock:
            entered.set()
            release.wait(timeout=2.0)
            return _mock_response(payload={"ok": True})

        with patch.object(session, "request", side_effect=_slow_request):
            worker = threading.Thread(target=lambda: client._make_request("GET", "species"))
            worker.start()
            assert entered.wait(timeout=1.0)
            with pytest.raises(AGRTimeoutError):
                client._make_request("GET", "species")
            release.set()
            worker.join(timeout=2.0)
        client.close()

    def test_wrapped_urllib3_read_timeout_maps_to_timeout_error(self) -> None:
        client = AGRCurationAPIClient(config=APIConfig(auth_token="tok", auth_mode="api_token"))
        session = client._get_http_session()
        wrapped = requests.ConnectionError(Urllib3ReadTimeoutError(None, "https://example.org", "Read timed out"))
        with patch.object(session, "request", side_effect=wrapped):
            with pytest.raises(AGRTimeoutError):
                client._make_request("POST", "doterm/search", {})
        client.close()

    def test_concurrent_http_session_init_creates_single_session(self) -> None:
        client = AGRCurationAPIClient(config=APIConfig(auth_token="tok", auth_mode="api_token"))
        created: List[requests.Session] = []

        real_session_cls = requests.Session

        def _tracked_session() -> requests.Session:
            time.sleep(0.01)
            sess = real_session_cls()
            created.append(sess)
            return sess

        with patch("agr_curation_api.client.requests.Session", side_effect=_tracked_session):
            with ThreadPoolExecutor(max_workers=6) as pool:
                sessions = list(pool.map(lambda _: client._get_http_session(), range(6)))

        assert len(created) == 1
        assert all(s is created[0] for s in sessions)
        client.close()


class TestTypedAutocompleteMethods:
    def test_autocomplete_ontology_builds_filters_and_reranks_exact_curie(self) -> None:
        mock_req = MagicMock(
            return_value={
                "totalResults": 2,
                "results": [
                    {
                        "curie": "DOID:0060369",
                        "name": "Parkinson's disease 6",
                        "namespace": "disease_ontology",
                        "obsolete": False,
                        "subsets": ["DO_rare_slim"],
                        "synonyms": [{"name": "PARK6"}],
                    },
                    {
                        "curie": "DOID:14330",
                        "name": "Parkinson's disease",
                        "namespace": "disease_ontology",
                        "obsolete": False,
                        "subsets": ["DO_FlyBase_slim"],
                        "synonyms": [{"name": "paralysis agitans"}],
                    },
                ],
            }
        )
        api = APIMethods(mock_req)
        assert api.autocomplete_ontology("DO", "   ") == []
        mock_req.assert_not_called()

        hits = api.autocomplete_ontology("DO", "DOID:14330", limit=15)
        assert len(hits) == 2
        assert isinstance(hits[0], AutocompleteHit)
        assert hits[0].locator == "DOID:14330"
        assert hits[0].label == "Parkinson's disease"
        assert hits[0].synonyms == ["paralysis agitans"]

        method, url, body = mock_req.call_args.args
        assert method == "POST"
        assert url == "doterm/search?limit=15&page=0"
        assert body["searchFilters"]["obsoleteFilter"] == {"obsolete": {"queryString": False}}
        assert "synonyms.name" in body["searchFilters"]["queryFilter"]

    def test_autocomplete_ontology_supports_eco_subset_and_go_namespace(self) -> None:
        mock_req = MagicMock(return_value={"totalResults": 0, "results": []})
        api = APIMethods(mock_req)

        api.autocomplete_ontology("ecoterm", "direct", subset="agr_eco_terms")
        _, url, body = mock_req.call_args.args
        assert url == "ecoterm/search?limit=15&page=0"
        assert set(body["searchFilters"]["queryFilter"]) == {"curie", "name", "abbreviation"}
        assert body["searchFilters"]["subsetFilter"]["subsets"]["queryString"] == "agr_eco_terms"

        api.autocomplete_ontology("GO", "nucleus", namespace="cellular_component")
        _, url, body = mock_req.call_args.args
        assert url == "goterm/search?limit=15&page=0"
        assert body["searchFilters"]["namespaceFilter"]["namespace"]["queryString"] == "cellular_component"

        with pytest.raises(AGRValidationError):
            api.autocomplete_ontology("unknown_ontology", "test")

    def test_autocomplete_ontology_accepts_full_registry_and_enforces_scope_filters(self) -> None:
        mock_req = MagicMock(
            return_value={
                "totalResults": 4,
                "results": [
                    {
                        "curie": "GO:0005634",
                        "name": "nucleus",
                        "namespace": "cellular_component",
                        "obsolete": False,
                        "internal": False,
                        "subsets": ["goslim_generic"],
                    },
                    {
                        "curie": "GO:9999991",
                        "name": "wrong namespace",
                        "namespace": "biological_process",
                        "obsolete": False,
                        "internal": False,
                        "subsets": ["goslim_generic"],
                    },
                    {
                        "curie": "GO:9999992",
                        "name": "internal term",
                        "namespace": "cellular_component",
                        "obsolete": False,
                        "internal": True,
                        "subsets": ["goslim_generic"],
                    },
                    {
                        "curie": "GO:9999993",
                        "name": "wrong subset",
                        "namespace": "cellular_component",
                        "obsolete": False,
                        "internal": False,
                        "subsets": ["other_slim"],
                    },
                ],
            }
        )
        api = APIMethods(mock_req)
        hits = api.autocomplete_ontology("GO", "nucleus", namespace="cellular_component", subset="goslim_generic")
        assert [h.locator for h in hits] == ["GO:0005634"]

        _, _, body = mock_req.call_args.args
        sf = body["searchFilters"]
        assert sf["internalFilter"] == {"internal": {"queryString": False}}
        assert sf["namespaceFilter"]["namespace"]["queryType"] == "matchQuery"
        assert sf["namespaceFilter"]["namespace"]["useKeywordFields"] is True
        assert sf["subsetFilter"]["subsets"]["queryType"] == "matchQuery"
        assert sf["subsetFilter"]["subsets"]["useKeywordFields"] is True

        # Canonical endpoints beyond the original core subset work too
        for ont, expected_ep in [("HP", "hpterm"), ("SO", "soterm"), ("UBERON", "uberonterm")]:
            api.autocomplete_ontology(ont, "head")
            assert mock_req.call_args.args[1] == f"{expected_ep}/search?limit=15&page=0"

    def test_autocomplete_entities_separates_obsolete_and_internal_and_expands_compact_allele(self) -> None:
        mock_req = MagicMock(
            return_value={
                "totalResults": 1,
                "results": [
                    {
                        "curie": "AGRKB:106000003087884",
                        "primaryExternalId": "FB:FBal0285139",
                        "alleleSymbol": {"displayText": "crb<sup>4</sup>", "formatText": "crb[4]"},
                        "taxon": {"curie": "NCBITaxon:7227"},
                        "obsolete": False,
                        "internal": False,
                    }
                ],
            }
        )
        api = APIMethods(mock_req)
        hits = api.autocomplete_entities("allele", "crb4", taxa=["NCBITaxon:7227"])
        assert len(hits) == 1
        assert hits[0].locator == "FB:FBal0285139"
        assert hits[0].secondary_locator == "AGRKB:106000003087884"
        assert hits[0].label == "crb<sup>4</sup>"
        assert hits[0].taxon_curie == "NCBITaxon:7227"

        _, url, body = mock_req.call_args.args
        assert url == "allele/search?limit=15&page=0"
        sf = body["searchFilters"]
        # Separate filter groups ensure obsolete=false AND internal=false
        assert sf["obsoleteFilter"] == {"obsolete": {"queryString": False}}
        assert sf["internalFilter"] == {"internal": {"queryString": False}}
        assert sf["speciesFilter"]["taxon.curie"]["queryString"] == "NCBITaxon:7227"
        assert sf["queryFilter"]["symbol"]["queryString"] == "crb4 | crb[4]"

        # Non-compact / punctuated queries like Tg( or CURIEs are never rewritten
        api.autocomplete_entities("allele", "Tg(")
        assert mock_req.call_args.args[2]["searchFilters"]["queryFilter"]["symbol"]["queryString"] == "Tg("

        # Gene endpoint includes geneSystematicName.formatText
        api.autocomplete_entities("gene", "Lrrk2")
        assert "geneSystematicName.formatText" in mock_req.call_args.args[2]["searchFilters"]["queryFilter"]

    def test_autocomplete_entities_enforces_match_query_and_client_side_scope(self) -> None:
        mock_req = MagicMock(
            return_value={
                "totalResults": 3,
                "results": [
                    {
                        "curie": "AGRKB:106000003087884",
                        "primaryExternalId": "FB:FBal0285139",
                        "alleleSymbol": {"displayText": "crb<sup>4</sup>"},
                        "taxon": {"curie": "NCBITaxon:7227"},
                        "obsolete": False,
                        "internal": False,
                    },
                    {
                        "curie": "AGRKB:106000003087885",
                        "primaryExternalId": "MGI:999999",
                        "alleleSymbol": {"displayText": "Crb4"},
                        "taxon": {"curie": "NCBITaxon:10090"},
                        "obsolete": False,
                        "internal": False,
                    },
                    {
                        "curie": "AGRKB:106000003087886",
                        "primaryExternalId": "FB:FBal9999999",
                        "alleleSymbol": {"displayText": "crb4_internal"},
                        "taxon": {"curie": "NCBITaxon:7227"},
                        "obsolete": False,
                        "internal": True,
                    },
                ],
            }
        )
        api = APIMethods(mock_req)
        hits = api.autocomplete_entities("allele", "crb4", taxa=["NCBITaxon:7227"])
        assert [h.locator for h in hits] == ["FB:FBal0285139"]
        species_filter = mock_req.call_args.args[2]["searchFilters"]["speciesFilter"]["taxon.curie"]
        assert species_filter["queryType"] == "matchQuery"
        assert species_filter["useKeywordFields"] is True

    def test_autocomplete_entities_multi_taxon_uses_or_semantics_and_filters_client_side(self) -> None:
        mock_req = MagicMock(
            return_value={
                "totalResults": 3,
                "results": [
                    {
                        "curie": "AGRKB:1",
                        "primaryExternalId": "FB:FBgn0001",
                        "geneSymbol": {"displayText": "crb"},
                        "taxon": {"curie": "NCBITaxon:7227"},
                        "obsolete": False,
                        "internal": False,
                    },
                    {
                        "curie": "AGRKB:2",
                        "primaryExternalId": "MGI:1001",
                        "geneSymbol": {"displayText": "Crb1"},
                        "taxon": {"curie": "NCBITaxon:10090"},
                        "obsolete": False,
                        "internal": False,
                    },
                    {
                        "curie": "AGRKB:3",
                        "primaryExternalId": "WB:WBGene0001",
                        "geneSymbol": {"displayText": "crb-1"},
                        "taxon": {"curie": "NCBITaxon:6239"},
                        "obsolete": False,
                        "internal": False,
                    },
                ],
            }
        )
        api = APIMethods(mock_req)
        hits = api.autocomplete_entities("gene", "crb", taxa=["NCBITaxon:7227", "NCBITaxon:10090"])
        assert [h.locator for h in hits] == ["FB:FBgn0001", "MGI:1001"]
        species_filter = mock_req.call_args.args[2]["searchFilters"]["speciesFilter"]["taxon.curie"]
        assert species_filter["queryString"] == "NCBITaxon:7227 NCBITaxon:10090"
        assert species_filter["tokenOperator"] == "OR"
        assert species_filter["useKeywordFields"] is True
        assert "queryType" not in species_filter

    @pytest.mark.parametrize(
        "entity_type,slot_field",
        [
            ("gene", "geneSymbol"),
            ("allele", "alleleSymbol"),
            ("agm", "agmFullName"),
        ],
    )
    def test_autocomplete_entities_hides_internal_and_obsolete_nested_symbol_slots(
        self, entity_type: str, slot_field: str
    ) -> None:
        mock_req = MagicMock(
            return_value={
                "totalResults": 2,
                "results": [
                    {
                        "curie": "AGRKB:10",
                        "primaryExternalId": "MGI:10",
                        slot_field: {
                            "displayText": "SECRET_INTERNAL_NAME",
                            "formatText": "SECRET_INTERNAL_FMT",
                            "internal": True,
                            "obsolete": False,
                        },
                        "obsolete": False,
                        "internal": False,
                    },
                    {
                        "curie": "AGRKB:11",
                        "primaryExternalId": "MGI:11",
                        slot_field: {
                            "displayText": "OLD_OBSOLETE_NAME",
                            "formatText": "OLD_OBSOLETE_FMT",
                            "internal": False,
                            "obsolete": True,
                        },
                        "obsolete": False,
                        "internal": False,
                    },
                ],
            }
        )
        api = APIMethods(mock_req)
        hits = api.autocomplete_entities(entity_type, "MGI:1")
        assert len(hits) == 2
        for hit in hits:
            assert hit.label == hit.locator
            assert hit.details["format_text"] is None
            assert "SECRET_INTERNAL" not in hit.label
            assert "OLD_OBSOLETE" not in hit.label

    def test_autocomplete_references_uses_literature_document_endpoint_and_keyword_filters(self) -> None:
        mock_req = MagicMock(
            return_value={
                "totalResults": 1,
                "results": [
                    {
                        "curie": "AGRKB:101000000444513",
                        "title": "Monogenic Parkinson Disease Overview",
                        "short_citation": "Adam MP et al. (1993)",
                        "cross_references": [
                            {"curie": "PMID:99999999", "is_obsolete": True},
                            {"curie": "PMID:20301402", "is_obsolete": False},
                        ],
                    }
                ],
            }
        )
        api = APIMethods(mock_req)

        # Bare numeric PMID normalizes to PMID:<digits> with .keyword filters
        hits = api.autocomplete_references("20301402")
        _, url, body = mock_req.call_args.args
        assert url == "literature-reference/document/search?limit=15&page=0"
        assert body["searchFilters"]["curieFilter"] == {
            "curie.keyword": {"queryString": "PMID:20301402", "tokenOperator": "AND"},
            "cross_references.curie.keyword": {"queryString": "PMID:20301402", "tokenOperator": "AND"},
        }
        assert len(hits) == 1
        assert hits[0].locator == "AGRKB:101000000444513"
        assert hits[0].secondary_locator == "PMID:20301402"
        assert hits[0].details["cross_references"] == ["PMID:20301402"]

        # Free-text query searches title + citation + identifier fields
        api.autocomplete_references("Parkinson")
        qf = mock_req.call_args.args[2]["searchFilters"]["queryFilter"]
        assert "title" in qf
        assert "citation" in qf
        assert "short_citation" in qf

    def test_autocomplete_references_filters_obsolete_xrefs_and_handles_whitespace_queries(self) -> None:
        mock_req = MagicMock(
            return_value={
                "totalResults": 2,
                "results": [
                    {
                        "curie": "AGRKB:101000000444513",
                        "title": "   ",
                        "short_citation": "Adam MP et al. (1993)",
                        "cross_references": [
                            {"curie": "PMID:20301402", "is_obsolete": "true"},
                        ],
                    },
                    {
                        "curie": "AGRKB:101000000444514",
                        "title": "   ",
                        "short_citation": "Valid Paper (2024)",
                        "cross_references": [
                            {"curie": "PMID:20301402", "is_obsolete": "false"},
                        ],
                    },
                ],
            }
        )
        api = APIMethods(mock_req)
        # Only the hit with a non-obsolete matching cross-reference survives, and blank title falls back to short_citation
        hits = api.autocomplete_references("PMID:20301402")
        assert [h.locator for h in hits] == ["AGRKB:101000000444514"]
        assert hits[0].label == "Valid Paper (2024)"
        assert hits[0].secondary_locator == "PMID:20301402"

        # Whitespace query with a prefix like "FB: wing development" routes to free-text, not .keyword curieFilter
        api.autocomplete_references("FB: wing development")
        sf = mock_req.call_args.args[2]["searchFilters"]
        assert "queryFilter" in sf
        assert "curieFilter" not in sf


class _FakeExecuteResult:
    def __init__(self, rows: List[Any]) -> None:
        self._rows = rows

    def fetchall(self) -> List[Any]:
        return self._rows


class TestExactDatabaseVerification:
    def test_database_config_read_only_and_isolated_pool_options(self) -> None:
        cfg = DatabaseConfig(
            connection_url="postgresql://user:pass@localhost:6490/curation",
            pool_size=4,
            max_overflow=0,
            pool_timeout=0.25,
            statement_timeout_ms=750,
            read_only=True,
        )
        assert cfg.connection_string == "postgresql+psycopg2://user:pass@localhost:6490/curation"

        db = DatabaseMethods(config=cfg)
        with patch("agr_curation_api.db_methods.create_engine") as mock_create:
            db._get_engine()
            kwargs = mock_create.call_args.kwargs
            assert kwargs["pool_size"] == 4
            assert kwargs["max_overflow"] == 0
            assert kwargs["pool_timeout"] == 0.25
            assert kwargs["connect_args"]["options"] == "-c default_transaction_read_only=on -c statement_timeout=750"

    def test_database_config_validation_postgres_scheme_and_options_merge(self) -> None:
        with pytest.raises(ValueError):
            DatabaseConfig(pool_size=0)
        with pytest.raises(ValueError):
            DatabaseConfig(max_overflow=-1)
        with pytest.raises(ValueError):
            DatabaseConfig(pool_timeout=0)
        with pytest.raises(ValueError):
            DatabaseConfig(statement_timeout_ms=0)

        cfg = DatabaseConfig(
            connection_url="postgres://user:pass@localhost:6490/curation?options=-c%20search_path%3Dpublic",
            read_only=True,
            statement_timeout_ms=500,
        )
        assert cfg.connection_string.startswith("postgresql+psycopg2://user:pass@localhost:6490/curation")
        db = DatabaseMethods(config=cfg)
        with patch("agr_curation_api.db_methods.create_engine") as mock_create:
            db._get_engine()
            engine_url = str(mock_create.call_args.args[0])
            assert "options=" not in engine_url
            merged_options = mock_create.call_args.kwargs["connect_args"]["options"]
            assert "-c search_path=public" in merged_options
            assert "-c default_transaction_read_only=on" in merged_options
            assert "-c statement_timeout=500" in merged_options

    def test_concurrent_engine_and_es_init_and_close_cleans_es_client(self) -> None:
        es_cfg = LiteratureESConfig()
        es_cfg.host = "localhost"
        db = DatabaseMethods(
            config=DatabaseConfig(connection_url="postgresql://u:p@localhost/curation"),
            literature_es_config=es_cfg,
        )
        created_engines: List[MagicMock] = []
        created_es: List[MagicMock] = []

        def _make_engine(*args: Any, **kwargs: Any) -> MagicMock:
            time.sleep(0.01)
            eng = MagicMock()
            created_engines.append(eng)
            return eng

        def _make_es(*args: Any, **kwargs: Any) -> MagicMock:
            time.sleep(0.01)
            es = MagicMock()
            created_es.append(es)
            return es

        with patch("agr_curation_api.db_methods.create_engine", side_effect=_make_engine), patch(
            "opensearchpy.OpenSearch", side_effect=_make_es
        ):
            with ThreadPoolExecutor(max_workers=6) as pool:
                engines = list(pool.map(lambda _: db._get_engine(), range(6)))
                es_clients = list(pool.map(lambda _: db._get_literature_es_client(), range(6)))

        assert len(created_engines) == 1
        assert all(e is created_engines[0] for e in engines)
        assert len(created_es) == 1
        assert all(c is created_es[0] for c in es_clients)

        db.close()
        created_engines[0].dispose.assert_called_once()
        created_es[0].close.assert_called_once()

    def test_session_factory_binds_fresh_engine_after_close_atomically(self) -> None:
        db = DatabaseMethods(config=DatabaseConfig(connection_url="postgresql://u:p@localhost/curation"))
        eng_a = MagicMock(name="engine_a")
        eng_b = MagicMock(name="engine_b")
        with patch("agr_curation_api.db_methods.create_engine", side_effect=[eng_a, eng_b]):
            factory_a = db._get_session_factory()
            assert factory_a.kw["bind"] is eng_a
            db.close()
            eng_a.dispose.assert_called_once()
            factory_b = db._get_session_factory()
            assert factory_b.kw["bind"] is eng_b
            assert db._engine is eng_b
            db.close()
            eng_b.dispose.assert_called_once()

    def test_get_ontology_term_exact_enforces_subset_and_returns_typed_record(self) -> None:
        db = DatabaseMethods(config=DatabaseConfig(connection_url="postgresql://u:p@localhost/curation"))
        fake_session = MagicMock()
        fake_session.execute.side_effect = [
            _FakeExecuteResult([(10, "ECO:0000266", "sequence orthology", "ECOTerm", "eco", "ISO", False, False)]),
            _FakeExecuteResult([("agr_eco_terms",), ("valid_with_gene",)]),
        ]
        with patch.object(db, "_create_session", return_value=fake_session):
            record = db.get_ontology_term_exact("ECO:0000266", ontology_type="ECOTerm", subset="agr_eco_terms")

        assert isinstance(record, ExactOntologyTermRecord)
        assert record.id == 10
        assert record.curie == "ECO:0000266"
        assert record.subsets == ["agr_eco_terms", "valid_with_gene"]
        first_sql = str(fake_session.execute.call_args_list[0].args[0])
        assert "o.curie = :curie" in first_sql
        assert "ontologyterm_subsets" in first_sql
        fake_session.close.assert_called_once()

    def test_get_entity_exact_uses_single_index_and_rejects_secondary_identifier_mismatch(self) -> None:
        db = DatabaseMethods(config=DatabaseConfig(connection_url="postgresql://u:p@localhost/curation"))
        row = (
            42,
            "AGRKB:108000000045346",
            "SGD:S000203468",
            "S000203468",
            False,
            False,
            "NCBITaxon:947036",
            "SGD",
            "FL100",
            "FL100",
        )

        # Matching primary + secondary succeeds
        sess_ok = MagicMock()
        sess_ok.execute.return_value = _FakeExecuteResult([row])
        with patch.object(db, "_create_session", return_value=sess_ok):
            rec = db.get_entity_exact(
                "SGD:S000203468",
                entity_type="agm",
                secondary_identifier="AGRKB:108000000045346",
                taxa=["NCBITaxon:947036"],
            )
        assert isinstance(rec, ExactEntityRecord)
        assert rec.curie == "AGRKB:108000000045346"
        assert rec.primary_external_id == "SGD:S000203468"
        sql_text = str(sess_ok.execute.call_args.args[0])
        assert "b.primaryexternalid = :identifier" in sql_text
        assert "JOIN affectedgenomicmodel sub" in sql_text
        assert "AND s.internal = false" in sql_text

        # Cross-environment AGRKB mismatch is explicitly rejected (returns None)
        sess_mismatch = MagicMock()
        sess_mismatch.execute.return_value = _FakeExecuteResult([row])
        with patch.object(db, "_create_session", return_value=sess_mismatch):
            mismatch = db.get_entity_exact(
                "SGD:S000203468",
                entity_type="agm",
                secondary_identifier="AGRKB:108000000045347",
            )
        assert mismatch is None

        # Rows with NULL curie must return None rather than stringifying to "None"
        null_curie_row = (43, None, "SGD:S000203468", None, False, False, "NCBITaxon:947036", "SGD", "FL100", "FL100")
        sess_null = MagicMock()
        sess_null.execute.return_value = _FakeExecuteResult([null_curie_row])
        with patch.object(db, "_create_session", return_value=sess_null):
            assert db.get_entity_exact("SGD:S000203468", entity_type="agm") is None

        # Lowercase agrkb: prefix normalizes to uppercase AGRKB: for exact b.curie index lookup and secondary check
        sess_lower = MagicMock()
        sess_lower.execute.return_value = _FakeExecuteResult([row])
        with patch.object(db, "_create_session", return_value=sess_lower):
            rec_lower = db.get_entity_exact(
                "agrkb:108000000045346",
                entity_type="agm",
                secondary_identifier="SGD:S000203468",
            )
        assert rec_lower is not None
        assert rec_lower.curie == "AGRKB:108000000045346"
        assert "b.curie = :identifier" in str(sess_lower.execute.call_args.args[0])
        assert sess_lower.execute.call_args.args[1]["identifier"] == "AGRKB:108000000045346"

        sess_sec_lower = MagicMock()
        sess_sec_lower.execute.return_value = _FakeExecuteResult([row])
        with patch.object(db, "_create_session", return_value=sess_sec_lower):
            rec_sec_lower = db.get_entity_exact(
                "SGD:S000203468",
                entity_type="agm",
                secondary_identifier="agrkb:108000000045346",
            )
        assert rec_sec_lower is not None
        assert rec_sec_lower.curie == "AGRKB:108000000045346"

        # Distinct AGR: prefix must NOT be rewritten to AGRKB: in primary or secondary paths
        sess_agr_primary = MagicMock()
        sess_agr_primary.execute.return_value = _FakeExecuteResult([])
        with patch.object(db, "_create_session", return_value=sess_agr_primary):
            assert db.get_entity_exact("AGR:108000000045346", entity_type="agm") is None
        assert "b.primaryexternalid = :identifier" in str(sess_agr_primary.execute.call_args.args[0])
        assert sess_agr_primary.execute.call_args.args[1]["identifier"] == "AGR:108000000045346"

        sess_agr_secondary = MagicMock()
        sess_agr_secondary.execute.return_value = _FakeExecuteResult([row])
        with patch.object(db, "_create_session", return_value=sess_agr_secondary):
            assert (
                db.get_entity_exact(
                    "SGD:S000203468",
                    entity_type="agm",
                    secondary_identifier="AGR:108000000045346",
                )
                is None
            )

    def test_get_reference_exact_queries_reference_curie_directly(self) -> None:
        db = DatabaseMethods(config=DatabaseConfig(connection_url="postgresql://u:p@localhost/curation"))
        fake_session = MagicMock()
        fake_session.execute.return_value = _FakeExecuteResult(
            [(533861, "AGRKB:101000000720231", "FlyBase (2018)", False)]
        )
        with patch.object(db, "_create_session", return_value=fake_session), patch.object(
            db, "search_references", side_effect=AssertionError("must not call fuzzy search_references")
        ):
            ref = db.get_reference_exact("AGRKB:101000000720231")

        assert ref is not None
        assert ref.reference_id == 533861
        assert ref.curie == "AGRKB:101000000720231"
        assert ref.source == "curation_db"
        sql_text = str(fake_session.execute.call_args.args[0])
        assert "r.curie = :curie" in sql_text

    def test_get_literature_reference_by_curie_requires_exact_curie_keyword_match(self) -> None:
        es_cfg = LiteratureESConfig()
        es_cfg.host = "localhost"
        db = DatabaseMethods(literature_es_config=es_cfg)
        fake_es = MagicMock()
        fake_es.search.return_value = {
            "hits": {
                "hits": [
                    {
                        "_source": {
                            "curie": "AGRKB:101000000444513",
                            "title": "Monogenic Parkinson Disease Overview",
                            "citation": "Full long citation text",
                            "short_citation": "Adam MP et al. (1993)",
                            "cross_references": [
                                {"curie": "PMID:20301402", "is_obsolete": False},
                                {"curie": "PMID:00000001", "is_obsolete": True},
                            ],
                        }
                    }
                ]
            }
        }
        with patch.object(db, "_get_literature_es_client", return_value=fake_es):
            ref = db.get_literature_reference_by_curie("AGRKB:101000000444513")

        assert ref is not None
        assert ref.curie == "AGRKB:101000000444513"
        assert ref.title == "Monogenic Parkinson Disease Overview"
        assert ref.short_citation == "Adam MP et al. (1993)"
        assert ref.cross_references == ["PMID:20301402"]
        body = fake_es.search.call_args.kwargs["body"]
        assert body["query"] == {"term": {"curie.keyword": "agrkb:101000000444513"}}
        assert "_source" in body
        assert "short_citation" in body["_source"]
