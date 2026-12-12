"""REST API methods for AGR Curation API Client.

This module contains methods that interact with the AGR Curation REST API endpoints.
"""

import logging
import re
from datetime import datetime
from typing import Optional, Dict, Any, List, Literal, Sequence, Tuple, Union, Callable

from pydantic import ValidationError

from .models import (
    AutocompleteHit,
    Gene,
    NCBITaxonTerm,
    OntologyTerm,
    ExpressionAnnotation,
    Allele,
    AffectedGenomicModel,
    APIResponse,
)
from .exceptions import AGRValidationError

logger = logging.getLogger(__name__)

# Canonical A-Team OpenSearch ontology endpoints (all 48 endpoints from agr_curation Endpoints.js).
ONTOLOGY_AUTOCOMPLETE_ENDPOINTS: Dict[str, str] = {
    "anatomicalterm": "anatomicalterm",
    "apoterm": "apoterm",
    "apo": "apoterm",
    "atpterm": "atpterm",
    "atp": "atpterm",
    "bspoterm": "bspoterm",
    "bspo": "bspoterm",
    "btoterm": "btoterm",
    "bto": "btoterm",
    "chebiterm": "chebiterm",
    "chebi": "chebiterm",
    "chemicalterm": "chemicalterm",
    "clterm": "clterm",
    "cl": "clterm",
    "cmoterm": "cmoterm",
    "cmo": "cmoterm",
    "daoterm": "daoterm",
    "dao": "daoterm",
    "fbbt": "daoterm",
    "doterm": "doterm",
    "do": "doterm",
    "doid": "doterm",
    "ecoterm": "ecoterm",
    "eco": "ecoterm",
    "emapaterm": "emapaterm",
    "emapa": "emapaterm",
    "experimentalconditionontologyterm": "experimentalconditionontologyterm",
    "fbcvterm": "fbcvterm",
    "fbcv": "fbcvterm",
    "fbdvterm": "fbdvterm",
    "fbdv": "fbdvterm",
    "genoterm": "genoterm",
    "geno": "genoterm",
    "goterm": "goterm",
    "go": "goterm",
    "hpterm": "hpterm",
    "hp": "hpterm",
    "materm": "materm",
    "ma": "materm",
    "miterm": "miterm",
    "mi": "miterm",
    "mmoterm": "mmoterm",
    "mmo": "mmoterm",
    "mmusdvterm": "mmusdvterm",
    "mmusdv": "mmusdvterm",
    "modterm": "modterm",
    "mod": "modterm",
    "mpathterm": "mpathterm",
    "mpath": "mpathterm",
    "mpterm": "mpterm",
    "mp": "mpterm",
    "ncbitaxonterm": "ncbitaxonterm",
    "ncbitaxon": "ncbitaxonterm",
    "obiterm": "obiterm",
    "obi": "obiterm",
    "patoterm": "patoterm",
    "pato": "patoterm",
    "phenotypeterm": "phenotypeterm",
    "pwterm": "pwterm",
    "pw": "pwterm",
    "roterm": "roterm",
    "ro": "roterm",
    "rsterm": "rsterm",
    "rs": "rsterm",
    "soterm": "soterm",
    "so": "soterm",
    "uberonterm": "uberonterm",
    "uberon": "uberonterm",
    "vtterm": "vtterm",
    "vt": "vtterm",
    "wbbtterm": "wbbtterm",
    "wbbt": "wbbtterm",
    "wblsterm": "wblsterm",
    "wbls": "wblsterm",
    "wbphenotypeterm": "wbphenotypeterm",
    "wbphenotype": "wbphenotypeterm",
    "xbaterm": "xbaterm",
    "xba": "xbaterm",
    "xbedterm": "xbedterm",
    "xbed": "xbedterm",
    "xbsterm": "xbsterm",
    "xbs": "xbsterm",
    "xcoterm": "xcoterm",
    "xco": "xcoterm",
    "xpoterm": "xpoterm",
    "xpo": "xpoterm",
    "xsmoterm": "xsmoterm",
    "xsmo": "xsmoterm",
    "zecoterm": "zecoterm",
    "zeco": "zecoterm",
    "zfaterm": "zfaterm",
    "zfa": "zfaterm",
    "zfsterm": "zfsterm",
    "zfs": "zfsterm",
}

ONTOLOGY_AUTOCOMPLETE_FIELDS: Tuple[str, ...] = (
    "curie",
    "name",
    "crossReferences.displayName",
    "crossReferences.referencedCurie",
    "secondaryIdentifiers",
    "synonyms.name",
)
ECO_AUTOCOMPLETE_FIELDS: Tuple[str, ...] = ("curie", "name", "abbreviation")
BIOLOGICAL_ENTITY_AUTOCOMPLETE_FIELDS: Tuple[str, ...] = (
    "curie",
    "primaryExternalId",
    "modInternalId",
    "crossReferences.displayName",
    "crossReferences.resourceDescriptorPage.name",
    "crossReferences.referencedCurie",
    "name",
    "symbol",
    "synonyms",
    "secondaryIds",
)
GENE_AUTOCOMPLETE_FIELDS: Tuple[str, ...] = BIOLOGICAL_ENTITY_AUTOCOMPLETE_FIELDS + ("geneSystematicName.formatText",)
LITERATURE_REFERENCE_AUTOCOMPLETE_FIELDS: Tuple[str, ...] = (
    "title",
    "citation",
    "short_citation",
    "curie",
    "cross_references.curie",
    "cross_references.name",
)

_COMPACT_ALLELE_RE = re.compile(r"^([A-Za-z][A-Za-z0-9_-]*[A-Za-z])(\d+)$")
_REFERENCE_ID_RE = re.compile(
    r"^(?:AGRKB|AGR|PMID|PMCID|DOI|FB|MGI|RGD|SGD|WB|WORMBASE|ZFIN|XB|XENBASE):\S+$",
    re.IGNORECASE,
)
_AGRKB_PREFIX_RE = re.compile(r"^AGR(?:KB)?:", re.IGNORECASE)
_DIGITS_ONLY_RE = re.compile(r"^\d{5,10}$")


def _is_obsolete_flag(value: Any) -> bool:
    """Coerce bool or string ``'true'`` obsolete flags consistently with ES mappings."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() == "true"
    return False


def _trimmed_str(value: Any) -> Optional[str]:
    if isinstance(value, str):
        cleaned = value.strip()
        return cleaned or None
    return None


def _resolve_ontology_endpoint(ontology_endpoint: str) -> str:
    key = ontology_endpoint.strip().lower()
    endpoint = ONTOLOGY_AUTOCOMPLETE_ENDPOINTS.get(key)
    if endpoint is None:
        raise AGRValidationError(f"Unsupported ontology autocomplete endpoint: {ontology_endpoint!r}")
    return endpoint


def _expand_compact_allele_query(query: str) -> str:
    """Expand compact allele symbols (e.g. ``crb4``) to ``crb4 | crb[4]``."""
    match = _COMPACT_ALLELE_RE.match(query)
    if not match:
        return query
    stem, suffix = match.groups()
    return f"{query} | {stem}[{suffix}]"


def _build_autocomplete_field_group(query: str, fields: Sequence[str]) -> Dict[str, Dict[str, Any]]:
    return {
        field: {
            "queryString": query,
            "tokenOperator": "AND",
            "useKeywordFields": True,
        }
        for field in fields
    }


def _rerank_exact_autocomplete_hits(hits: List[AutocompleteHit], query: str) -> List[AutocompleteHit]:
    """Deterministically promote exact identifier/label matches ahead of upstream relevance order."""
    needle = query.strip().casefold()
    if not needle or len(hits) <= 1:
        return hits

    def _tier(hit: AutocompleteHit) -> int:
        if hit.locator.casefold() == needle:
            return 0
        if hit.secondary_locator and hit.secondary_locator.casefold() == needle:
            return 0
        if hit.identifier and hit.identifier.casefold() == needle:
            return 0
        if hit.label.casefold() == needle:
            return 1
        return 2

    return sorted(hits, key=_tier)


class APIMethods:
    """REST API methods for AGR entities.

    This class contains all methods that use the REST API endpoints.
    It expects to be initialized with a request function that handles
    the actual HTTP communication.
    """

    def __init__(self, make_request_func: Callable[..., Dict[str, Any]]) -> None:
        """Initialize API methods.

        Args:
            make_request_func: Function to make HTTP requests
                Should have signature: func(method: str, endpoint: str, data: Optional[Dict]) -> Dict
        """
        self._make_request = make_request_func

    # Gene endpoints
    def get_genes(
        self,
        data_provider: Optional[str] = None,
        taxon: Optional[str] = None,
        limit: int = 5000,
        page: int = 0,
        updated_after: Optional[Union[str, datetime]] = None,
        include_obsolete: bool = False,
        _apply_data_provider_filter: Optional[Callable[..., None]] = None,
        _apply_taxon_filter: Optional[Callable[..., None]] = None,
        _apply_date_sorting: Optional[Callable[..., None]] = None,
        _filter_by_date: Optional[Callable[..., Any]] = None,
    ) -> List[Gene]:
        """Get genes from REST API.

        Args:
            data_provider: Filter by data provider abbreviation (e.g., 'WB', 'MGI')
            taxon: Filter by taxon CURIE (e.g., 'NCBITaxon:6239')
            limit: Number of results per page
            page: Page number (0-based)
            updated_after: Filter for entities updated after this date (ISO format string or datetime)
            include_obsolete: If False, filter out obsolete genes (default: False)
            _apply_data_provider_filter: Helper function for applying data provider filter
            _apply_taxon_filter: Helper function for applying taxon filter
            _apply_date_sorting: Helper function for applying date sorting
            _filter_by_date: Helper function for filtering by date

        Returns:
            List of Gene objects
        """
        req_data: Dict[str, Any] = {}
        if _apply_data_provider_filter:
            _apply_data_provider_filter(req_data, data_provider)
        if _apply_taxon_filter:
            _apply_taxon_filter(req_data, taxon)
        if _apply_date_sorting:
            _apply_date_sorting(req_data, updated_after)

        url = f"gene/search?limit={limit}&page={page}"
        response_data = self._make_request("POST", url, req_data)

        genes = []
        if "results" in response_data:
            for gene_data in response_data["results"]:
                try:
                    gene = Gene(**gene_data)
                    # Filter obsolete genes if requested
                    if not include_obsolete and gene.obsolete:
                        continue
                    genes.append(gene)
                except ValidationError as e:
                    logger.warning(f"Failed to parse gene data: {e}")

        # Filter by date if specified
        if _filter_by_date and updated_after:
            genes = _filter_by_date(genes, updated_after)

        return genes

    def get_gene(self, gene_id: str) -> Optional[Gene]:
        """Get a specific gene by ID.

        Args:
            gene_id: Gene curie or primary external ID

        Returns:
            Gene object or None if not found
        """
        try:
            response_data = self._make_request("GET", f"gene/{gene_id}")
            entity = response_data.get("entity", response_data)
            return Gene(**entity)
        except Exception:
            return None

    # Species endpoints (NCBITaxonTerm)
    def get_species(
        self,
        limit: int = 100,
        page: int = 0,
        updated_after: Optional[Union[str, datetime]] = None,
        _apply_date_sorting: Optional[Callable[..., None]] = None,
        _filter_by_date: Optional[Callable[..., Any]] = None,
    ) -> List[NCBITaxonTerm]:
        """Get species data from REST API using NCBITaxonTerm endpoint.

        This method retrieves NCBI Taxonomy terms which represent species
        and other taxonomic entities.

        Args:
            limit: Number of results per page
            page: Page number (0-based)
            updated_after: Filter for entities updated after this date (ISO format string or datetime)
            _apply_date_sorting: Helper function for applying date sorting
            _filter_by_date: Helper function for filtering by date

        Returns:
            List of NCBITaxonTerm objects representing species
        """
        req_data: Dict[str, Any] = {}
        if _apply_date_sorting:
            _apply_date_sorting(req_data, updated_after)

        url = f"ncbitaxonterm/search?limit={limit}&page={page}"
        response_data = self._make_request("POST", url, req_data)

        species_list = []
        if "results" in response_data:
            for taxon_data in response_data["results"]:
                try:
                    species_list.append(NCBITaxonTerm(**taxon_data))
                except ValidationError as e:
                    logger.warning(f"Failed to parse NCBITaxon data: {e}")

        # Filter by date if specified
        if _filter_by_date and updated_after:
            species_list = _filter_by_date(species_list, updated_after)

        return species_list

    # Resource descriptor endpoints
    def find_resource_descriptors_for_public(
        self, limit: int = 5000, page: int = 0, view: str = "ResourceDescriptorView"
    ) -> List[Dict[str, Any]]:
        """Fetch resource descriptors from the public findForPublic endpoint.

        The default ``ForPublic`` view omits resourcePages/synonyms/idPattern/idExample,
        so ``view`` defaults to ``ResourceDescriptorView`` (which extends FieldsOnly) to
        return the full field set. ``limit`` defaults high so all descriptors come back in
        a single page (the endpoint only populates totalResults in count-only mode).

        Args:
            limit: Number of results per page (default high to fetch all at once)
            page: Page number (0-based)
            view: JSON view class name controlling response serialization

        Returns:
            List of raw resource descriptor dicts from the response ``results`` array
        """
        url = f"resourcedescriptor/findForPublic?limit={limit}&page={page}&view={view}"
        response_data = self._make_request("POST", url, {})
        return list(response_data.get("results", []))

    def get_ncbi_taxon_terms(
        self,
        limit: int = 100,
        page: int = 0,
        updated_after: Optional[Union[str, datetime]] = None,
        _apply_date_sorting: Optional[Callable[..., None]] = None,
        _filter_by_date: Optional[Callable[..., Any]] = None,
    ) -> List[NCBITaxonTerm]:
        """Get NCBI Taxon terms from REST API.

        This is an alias for get_species() that makes the return type clearer.

        Args:
            limit: Number of results per page
            page: Page number (0-based)
            updated_after: Filter for entities updated after this date
            _apply_date_sorting: Helper function for applying date sorting
            _filter_by_date: Helper function for filtering by date

        Returns:
            List of NCBITaxonTerm objects
        """
        return self.get_species(
            limit=limit,
            page=page,
            updated_after=updated_after,
            _apply_date_sorting=_apply_date_sorting,
            _filter_by_date=_filter_by_date,
        )

    def get_ncbi_taxon_term(self, taxon_id: str) -> Optional[NCBITaxonTerm]:
        """Get a specific NCBI Taxon term by ID.

        Args:
            taxon_id: NCBI Taxon CURIE (e.g., 'NCBITaxon:9606' for human)

        Returns:
            NCBITaxonTerm object or None if not found
        """
        try:
            response_data = self._make_request("GET", f"ncbitaxonterm/{taxon_id}")
            entity = response_data.get("entity", response_data)
            return NCBITaxonTerm(**entity)
        except Exception:
            return None

    def get_or_create_species(self, taxon_id: str) -> NCBITaxonTerm:
        """Get or create a species (NCBITaxonTerm) in the A-Team system.

        Calls GET /api/ncbitaxonterm/NCBITaxon:{taxonId} which returns
        the existing taxon or auto-imports it from NCBI if it doesn't
        already exist.

        Args:
            taxon_id: Numeric NCBI Taxon ID (e.g., '6239') or full CURIE
                      (e.g., 'NCBITaxon:6239')

        Returns:
            NCBITaxonTerm object (existing or newly imported)

        Raises:
            AGRAPIError: If the taxon could not be retrieved or imported
        """
        from .exceptions import AGRAPIError

        if not taxon_id.startswith("NCBITaxon:"):
            taxon_id = f"NCBITaxon:{taxon_id}"

        response_data = self._make_request("GET", f"ncbitaxonterm/{taxon_id}")

        error_msg = response_data.get("errorMessage")
        error_msgs = response_data.get("errorMessages")
        if error_msg:
            raise AGRAPIError(f"Failed to get or create species {taxon_id}: {error_msg}")
        if error_msgs:
            details = "; ".join(f"{k}: {v}" for k, v in error_msgs.items())
            raise AGRAPIError(f"Failed to get or create species {taxon_id}: {details}")

        entity = response_data.get("entity")
        if not entity:
            raise AGRAPIError(f"Failed to get or create species {taxon_id}: no entity in response")

        try:
            return NCBITaxonTerm(**entity)
        except ValidationError as e:
            raise AGRAPIError(f"Failed to parse species response for {taxon_id}: {e}") from e

    # Ontology endpoints
    def get_ontology_root_nodes(self, node_type: str) -> List[OntologyTerm]:
        """Get ontology root nodes.

        Args:
            node_type: Type of ontology node (e.g., 'goterm', 'doterm', 'anatomicalterm')

        Returns:
            List of OntologyTerm objects
        """
        response_data = self._make_request("GET", f"{node_type}/rootNodes")

        terms = []
        if "entities" in response_data:
            for term_data in response_data["entities"]:
                if not term_data.get("obsolete", False):
                    try:
                        terms.append(OntologyTerm(**term_data))
                    except ValidationError as e:
                        logger.warning(f"Failed to parse ontology term: {e}")

        return terms

    def get_ontology_node_children(self, node_curie: str, node_type: str) -> List[OntologyTerm]:
        """Get children of an ontology node.

        Args:
            node_curie: CURIE of the parent node
            node_type: Type of ontology node

        Returns:
            List of child OntologyTerm objects
        """
        response_data = self._make_request("GET", f"{node_type}/{node_curie}/children")

        terms = []
        if "entities" in response_data:
            for term_data in response_data["entities"]:
                if not term_data.get("obsolete", False):
                    try:
                        terms.append(OntologyTerm(**term_data))
                    except ValidationError as e:
                        logger.warning(f"Failed to parse ontology term: {e}")

        return terms

    # Expression annotation endpoints
    def get_expression_annotations(
        self,
        data_provider: str,
        limit: int = 5000,
        page: int = 0,
        updated_after: Optional[Union[str, datetime]] = None,
        _apply_data_provider_filter: Optional[Callable[..., None]] = None,
        _apply_date_sorting: Optional[Callable[..., None]] = None,
        _filter_by_date: Optional[Callable[..., Any]] = None,
    ) -> List[ExpressionAnnotation]:
        """Get expression annotations from REST API.

        Args:
            data_provider: Data provider abbreviation
            limit: Number of results per page
            page: Page number (0-based)
            updated_after: Filter for entities updated after this date
            _apply_data_provider_filter: Helper function for applying data provider filter
            _apply_date_sorting: Helper function for applying date sorting
            _filter_by_date: Helper function for filtering by date

        Returns:
            List of ExpressionAnnotation objects
        """
        req_data: Dict[str, Any] = {}
        if _apply_data_provider_filter:
            _apply_data_provider_filter(
                req_data, data_provider, "expressionAnnotationSubject.dataProvider.abbreviation"
            )
        if _apply_date_sorting:
            _apply_date_sorting(req_data, updated_after)

        url = f"gene-expression-annotation/search?limit={limit}&page={page}"

        response_data = self._make_request("POST", url, req_data)

        annotations = []
        if "results" in response_data:
            for annotation_data in response_data["results"]:
                try:
                    annotations.append(ExpressionAnnotation(**annotation_data))
                except ValidationError as e:
                    logger.warning(f"Failed to parse expression annotation: {e}")

        # Filter by date if specified
        if _filter_by_date and updated_after:
            annotations = _filter_by_date(annotations, updated_after)

        return annotations

    # Allele endpoints
    def get_alleles(
        self,
        data_provider: Optional[str] = None,
        limit: int = 5000,
        page: int = 0,
        updated_after: Optional[Union[str, datetime]] = None,
        transgenes_only: bool = False,
        _apply_data_provider_filter: Optional[Callable[..., None]] = None,
        _apply_date_sorting: Optional[Callable[..., None]] = None,
        _filter_by_date: Optional[Callable[..., Any]] = None,
    ) -> List[Allele]:
        """Get alleles from REST API.

        Args:
            data_provider: Filter by data provider abbreviation
            limit: Number of results per page
            page: Page number (0-based)
            updated_after: Filter for entities updated after this date
            transgenes_only: If True, return transgenes only (currently works for WB only)
            _apply_data_provider_filter: Helper function for applying data provider filter
            _apply_date_sorting: Helper function for applying date sorting
            _filter_by_date: Helper function for filtering by date

        Returns:
            List of Allele objects
        """
        from .exceptions import AGRAPIError

        if transgenes_only and data_provider != "WB":
            raise AGRAPIError("Not implemented: transgenes_only is only supported for WB data provider")

        req_data: Dict[str, Any] = {}
        if _apply_data_provider_filter:
            _apply_data_provider_filter(req_data, data_provider)
        if _apply_date_sorting:
            _apply_date_sorting(req_data, updated_after)

        url = f"allele/search?limit={limit}&page={page}"

        if transgenes_only and data_provider == "WB":
            if "searchFilters" not in req_data:
                req_data["searchFilters"] = {}
            req_data["searchFilters"]["primaryExternalIdFilter"] = {
                "primaryExternalId": {"queryString": "WB:WBTransgene", "tokenOperator": "OR"}
            }

        response_data = self._make_request("POST", url, req_data)

        alleles = []
        if "results" in response_data:
            for allele_data in response_data["results"]:
                try:
                    allele = Allele(**allele_data)
                    # Exclude internal entities (consistent with the DB queries)
                    if allele.internal:
                        continue
                    alleles.append(allele)
                except ValidationError as e:
                    logger.warning(f"Failed to parse allele data: {e}")

        # Filter by date if specified
        if _filter_by_date and updated_after:
            alleles = _filter_by_date(alleles, updated_after)

        return alleles

    def get_allele(self, allele_id: str) -> Optional[Allele]:
        """Get a specific allele by ID.

        Args:
            allele_id: Allele curie or primary external ID

        Returns:
            Allele object or None if not found
        """
        try:
            response_data = self._make_request("GET", f"allele/{allele_id}")
            entity = response_data.get("entity", response_data)
            return Allele(**entity)
        except Exception:
            return None

    # AGM (Affected Genomic Model) endpoints
    def get_agms(
        self,
        data_provider: Optional[str] = None,
        subtype: Optional[str] = None,
        limit: int = 5000,
        page: int = 0,
        updated_after: Optional[Union[str, datetime]] = None,
        _apply_data_provider_filter: Optional[Callable[..., None]] = None,
        _apply_date_sorting: Optional[Callable[..., None]] = None,
        _filter_by_date: Optional[Callable[..., Any]] = None,
    ) -> List[AffectedGenomicModel]:
        """Get Affected Genomic Models (AGMs) from REST API.

        Args:
            data_provider: Filter by data provider abbreviation (e.g., 'ZFIN' for zebrafish)
            subtype: Filter by AGM subtype name (e.g., 'strain', 'genotype')
            limit: Number of results per page
            page: Page number (0-based)
            updated_after: Filter for entities updated after this date
            _apply_data_provider_filter: Helper function for applying data provider filter
            _apply_date_sorting: Helper function for applying date sorting
            _filter_by_date: Helper function for filtering by date

        Returns:
            List of AffectedGenomicModel objects
        """
        req_data: Dict[str, Any] = {}
        if _apply_data_provider_filter:
            _apply_data_provider_filter(req_data, data_provider)

        if subtype:
            if "searchFilters" not in req_data:
                req_data["searchFilters"] = {}
            req_data["searchFilters"]["subtypeFilter"] = {
                "subtype.name": {"queryString": subtype, "tokenOperator": "OR"}
            }

        if _apply_date_sorting:
            _apply_date_sorting(req_data, updated_after)

        url = f"agm/search?limit={limit}&page={page}"
        response_data = self._make_request("POST", url, req_data)

        agms = []
        if "results" in response_data:
            for agm_data in response_data["results"]:
                try:
                    agm = AffectedGenomicModel(**agm_data)
                    # Exclude internal entities (consistent with the DB queries)
                    if agm.internal:
                        continue
                    agms.append(agm)
                except ValidationError as e:
                    logger.warning(f"Failed to parse AGM data: {e}")

        # Filter by date if specified
        if _filter_by_date and updated_after:
            agms = _filter_by_date(agms, updated_after)

        return agms

    def get_agm(self, agm_id: str) -> Optional[AffectedGenomicModel]:
        """Get a specific AGM by ID.

        Args:
            agm_id: AGM curie or primary external ID

        Returns:
            AffectedGenomicModel object or None if not found
        """
        try:
            response_data = self._make_request("GET", f"agm/{agm_id}")
            entity = response_data.get("entity", response_data)
            return AffectedGenomicModel(**entity)
        except Exception:
            return None

    def get_fish_models(
        self,
        limit: int = 5000,
        page: int = 0,
        updated_after: Optional[Union[str, datetime]] = None,
        _apply_data_provider_filter: Optional[Callable[..., None]] = None,
        _apply_date_sorting: Optional[Callable[..., None]] = None,
        _filter_by_date: Optional[Callable[..., Any]] = None,
    ) -> List[AffectedGenomicModel]:
        """Get zebrafish AGMs from REST API.

        Convenience method to get AGMs specifically for zebrafish (ZFIN).

        Args:
            limit: Number of results per page
            page: Page number (0-based)
            updated_after: Filter for entities updated after this date
            _apply_data_provider_filter: Helper function
            _apply_date_sorting: Helper function
            _filter_by_date: Helper function

        Returns:
            List of AffectedGenomicModel objects for zebrafish
        """
        return self.get_agms(
            data_provider="ZFIN",
            subtype="fish",
            limit=limit,
            page=page,
            updated_after=updated_after,
            _apply_data_provider_filter=_apply_data_provider_filter,
            _apply_date_sorting=_apply_date_sorting,
            _filter_by_date=_filter_by_date,
        )

    # Search methods
    def search_entities(
        self,
        entity_type: str,
        search_filters: Dict[str, Any],
        limit: int = 5000,
        page: int = 0,
        updated_after: Optional[Union[str, datetime]] = None,
        _apply_date_sorting: Optional[Callable[..., None]] = None,
    ) -> APIResponse:
        """Generic search method for any entity type.

        Args:
            entity_type: Type of entity to search (e.g., 'gene', 'allele', 'species')
            search_filters: Dictionary of search filters
            limit: Number of results per page
            page: Page number (0-based)
            updated_after: Filter for entities updated after this date
            _apply_date_sorting: Helper function for applying date sorting

        Returns:
            APIResponse with search results
        """
        req_data = search_filters.copy()
        if _apply_date_sorting:
            _apply_date_sorting(req_data, updated_after)

        url = f"{entity_type}/search?limit={limit}&page={page}"
        response_data = self._make_request("POST", url, req_data)

        try:
            return APIResponse(**response_data)
        except ValidationError as e:
            raise AGRValidationError(f"Invalid API response: {str(e)}")

    # Typed OpenSearch autocomplete methods
    def autocomplete_ontology(
        self,
        ontology_endpoint: str,
        query: str,
        *,
        limit: int = 15,
        namespace: Optional[str] = None,
        subset: Optional[str] = None,
        include_obsolete: bool = False,
        include_internal: bool = False,
    ) -> List[AutocompleteHit]:
        """Search an A-Team OpenSearch ontology endpoint for autocomplete suggestions.

        Rejects blank queries locally so an empty ``searchFilters`` payload never
        triggers an unbounded OpenSearch ``matchAll`` query. Structural filters
        (namespace, subset, obsolete, internal) use exact keyword ``matchQuery``
        predicates and are also verified on returned items.
        """
        cleaned = query.strip()
        if not cleaned:
            return []
        if limit < 1:
            raise AGRValidationError("limit must be >= 1")

        endpoint = _resolve_ontology_endpoint(ontology_endpoint)
        fields = ECO_AUTOCOMPLETE_FIELDS if endpoint == "ecoterm" else ONTOLOGY_AUTOCOMPLETE_FIELDS
        cleaned_namespace = _trimmed_str(namespace)
        cleaned_subset = _trimmed_str(subset)

        search_filters: Dict[str, Any] = {
            "queryFilter": _build_autocomplete_field_group(cleaned, fields),
        }
        if not include_obsolete:
            search_filters["obsoleteFilter"] = {"obsolete": {"queryString": False}}
        if not include_internal:
            search_filters["internalFilter"] = {"internal": {"queryString": False}}
        if cleaned_namespace:
            search_filters["namespaceFilter"] = {
                "namespace": {
                    "queryString": cleaned_namespace,
                    "tokenOperator": "AND",
                    "queryType": "matchQuery",
                    "useKeywordFields": True,
                }
            }
        if cleaned_subset:
            search_filters["subsetFilter"] = {
                "subsets": {
                    "queryString": cleaned_subset,
                    "tokenOperator": "AND",
                    "queryType": "matchQuery",
                    "useKeywordFields": True,
                }
            }

        response = self.search_entities(endpoint, {"searchFilters": search_filters}, limit=limit, page=0)
        hits: List[AutocompleteHit] = []
        for item in response.results or []:
            curie = _trimmed_str(item.get("curie"))
            if not curie:
                continue
            item_obsolete = _is_obsolete_flag(item.get("obsolete"))
            item_internal = _is_obsolete_flag(item.get("internal"))
            if not include_obsolete and item_obsolete:
                continue
            if not include_internal and item_internal:
                continue
            item_namespace = _trimmed_str(item.get("namespace"))
            if cleaned_namespace and (item_namespace is None or item_namespace.casefold() != cleaned_namespace.casefold()):
                continue

            raw_subsets = item.get("subsets") or []
            subsets = [s.strip() for s in raw_subsets if isinstance(s, str) and s.strip()]
            if cleaned_subset and not any(s.casefold() == cleaned_subset.casefold() for s in subsets):
                continue

            label = _trimmed_str(item.get("name")) or curie
            raw_synonyms = item.get("synonyms") or []
            synonyms = [
                syn["name"].strip()
                for syn in raw_synonyms
                if isinstance(syn, dict) and isinstance(syn.get("name"), str) and syn["name"].strip()
            ]
            hits.append(
                AutocompleteHit(
                    locator=curie,
                    label=label,
                    identifier=curie,
                    entity_type=endpoint,
                    namespace=item_namespace,
                    subsets=subsets,
                    synonyms=synonyms,
                    details={
                        "abbreviation": item.get("abbreviation"),
                        "definition": item.get("definition"),
                        "obsolete": item_obsolete,
                        "internal": item_internal,
                    },
                )
            )
        return _rerank_exact_autocomplete_hits(hits, cleaned)

    def autocomplete_entities(
        self,
        entity_type: Literal["gene", "allele", "agm"],
        query: str,
        *,
        limit: int = 15,
        taxa: Optional[Sequence[str]] = None,
        include_obsolete: bool = False,
        include_internal: bool = False,
        expand_compact_allele: bool = True,
    ) -> List[AutocompleteHit]:
        """Search A-Team OpenSearch ``gene``, ``allele``, or ``agm`` endpoints for autocomplete."""
        cleaned = query.strip()
        if not cleaned:
            return []
        if limit < 1:
            raise AGRValidationError("limit must be >= 1")
        if entity_type not in ("gene", "allele", "agm"):
            raise AGRValidationError(f"Unsupported entity_type for autocomplete: {entity_type!r}")

        search_query = (
            _expand_compact_allele_query(cleaned)
            if entity_type == "allele" and expand_compact_allele
            else cleaned
        )
        fields = GENE_AUTOCOMPLETE_FIELDS if entity_type == "gene" else BIOLOGICAL_ENTITY_AUTOCOMPLETE_FIELDS

        search_filters: Dict[str, Any] = {
            "queryFilter": _build_autocomplete_field_group(search_query, fields),
        }
        if not include_obsolete:
            search_filters["obsoleteFilter"] = {"obsolete": {"queryString": False}}
        if not include_internal:
            # Separate filter group so obsolete=false AND internal=false (never OR'd).
            search_filters["internalFilter"] = {"internal": {"queryString": False}}
        cleaned_taxa = [t.strip() for t in (taxa or ()) if t and t.strip()]
        allowed_taxa_lower = {t.casefold() for t in cleaned_taxa}
        if cleaned_taxa:
            species_clause: Dict[str, Any] = {
                "queryString": " ".join(cleaned_taxa),
                "tokenOperator": "OR",
                "useKeywordFields": True,
            }
            # BaseSQLDAO's matchQuery ignores tokenOperator and matches the whole string against
            # the keyword field, so use matchQuery for single-taxon exact lookup and simpleQueryString
            # OR + client-side taxon verification for multi-taxon queries.
            if len(cleaned_taxa) == 1:
                species_clause["queryType"] = "matchQuery"
            search_filters["speciesFilter"] = {"taxon.curie": species_clause}

        response = self.search_entities(entity_type, {"searchFilters": search_filters}, limit=limit, page=0)
        hits: List[AutocompleteHit] = []
        for item in response.results or []:
            curie = _trimmed_str(item.get("curie"))
            primary_ext = _trimmed_str(item.get("primaryExternalId"))
            locator = primary_ext or curie
            if not locator:
                continue
            item_obsolete = _is_obsolete_flag(item.get("obsolete"))
            item_internal = _is_obsolete_flag(item.get("internal"))
            if not include_obsolete and item_obsolete:
                continue
            if not include_internal and item_internal:
                continue

            taxon_obj = item.get("taxon")
            taxon_curie = _trimmed_str(taxon_obj.get("curie")) if isinstance(taxon_obj, dict) else None
            if allowed_taxa_lower and (taxon_curie is None or taxon_curie.casefold() not in allowed_taxa_lower):
                continue

            secondary = curie if curie and curie != locator else None

            slot_obj = (
                item.get("geneSymbol")
                if entity_type == "gene"
                else item.get("alleleSymbol")
                if entity_type == "allele"
                else item.get("agmFullName")
            )
            display_text: Optional[str] = None
            format_text: Optional[str] = None
            if isinstance(slot_obj, dict):
                slot_visible = (
                    (include_internal or not _is_obsolete_flag(slot_obj.get("internal")))
                    and (include_obsolete or not _is_obsolete_flag(slot_obj.get("obsolete")))
                )
                if slot_visible:
                    display_text = _trimmed_str(slot_obj.get("displayText"))
                    format_text = _trimmed_str(slot_obj.get("formatText"))
            label = display_text or format_text or _trimmed_str(item.get("name")) or locator

            hits.append(
                AutocompleteHit(
                    locator=locator,
                    secondary_locator=secondary,
                    label=label,
                    identifier=locator,
                    entity_type=entity_type,
                    taxon_curie=taxon_curie,
                    details={
                        "format_text": format_text,
                        "obsolete": item_obsolete,
                        "internal": item_internal,
                    },
                )
            )
        return _rerank_exact_autocomplete_hits(hits, cleaned)

    def autocomplete_references(
        self,
        query: str,
        *,
        limit: int = 15,
    ) -> List[AutocompleteHit]:
        """Search A-Team ``literature-reference/document/search`` for reference autocomplete.

        Uses exact ``.keyword`` identifier filters for AGRKB/PMID/DOI/MOD CURIEs
        (normalizing bare numeric PMIDs to ``PMID:<digits>``) and title/citation search
        for free-text queries. Drops hits whose only matching cross-reference is
        explicitly marked obsolete when cross-reference obsolescence metadata is present.
        """
        cleaned = query.strip()
        if not cleaned:
            return []
        if limit < 1:
            raise AGRValidationError("limit must be >= 1")

        normalized_id = f"PMID:{cleaned}" if _DIGITS_ONLY_RE.match(cleaned) else cleaned
        is_identifier_query = bool(_REFERENCE_ID_RE.match(normalized_id))
        is_xref_query = is_identifier_query and not bool(_AGRKB_PREFIX_RE.match(normalized_id))
        if is_identifier_query:
            search_filters: Dict[str, Any] = {
                "curieFilter": {
                    "curie.keyword": {"queryString": normalized_id, "tokenOperator": "AND"},
                    "cross_references.curie.keyword": {"queryString": normalized_id, "tokenOperator": "AND"},
                }
            }
        else:
            search_filters = {
                "queryFilter": _build_autocomplete_field_group(cleaned, LITERATURE_REFERENCE_AUTOCOMPLETE_FIELDS),
            }

        response = self.search_entities(
            "literature-reference/document",
            {"searchFilters": search_filters},
            limit=limit,
            page=0,
        )
        hits: List[AutocompleteHit] = []
        needle_lower = normalized_id.casefold()
        for item in response.results or []:
            curie = _trimmed_str(item.get("curie"))
            if not curie:
                continue
            title = _trimmed_str(item.get("title"))
            short_citation = _trimmed_str(item.get("short_citation"))
            citation = _trimmed_str(item.get("citation"))
            label = title or short_citation or citation or curie

            raw_xrefs = item.get("cross_references") or []
            xrefs: List[str] = []
            pmid: Optional[str] = None
            has_active_xref_match = False
            has_obsolete_xref_match = False
            for xr in raw_xrefs:
                if not isinstance(xr, dict):
                    continue
                xr_curie = _trimmed_str(xr.get("curie"))
                if not xr_curie:
                    continue
                obsolete = _is_obsolete_flag(xr.get("is_obsolete"))
                if xr_curie.casefold() == needle_lower:
                    if obsolete:
                        has_obsolete_xref_match = True
                    else:
                        has_active_xref_match = True
                if obsolete:
                    continue
                xrefs.append(xr_curie)
                if pmid is None and xr_curie.upper().startswith("PMID:"):
                    pmid = xr_curie

            if is_xref_query and has_obsolete_xref_match and not has_active_xref_match:
                continue

            hits.append(
                AutocompleteHit(
                    locator=curie,
                    secondary_locator=pmid,
                    label=label,
                    identifier=pmid or curie,
                    entity_type="literature_reference",
                    details={
                        "title": title,
                        "short_citation": short_citation,
                        "citation": citation,
                        "cross_references": xrefs,
                    },
                )
            )
        return _rerank_exact_autocomplete_hits(hits, normalized_id)
