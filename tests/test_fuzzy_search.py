#!/usr/bin/env python
"""Unit tests for entity search functionality in DatabaseMethods."""

import unittest
from unittest.mock import Mock, patch, MagicMock
from agr_curation_api.db_methods import DatabaseMethods, DatabaseConfig
from agr_curation_api.exceptions import AGRAPIError


class TestEntitySearch(unittest.TestCase):
    """Test suite for search_entities method."""

    def setUp(self):
        """Set up test fixtures."""
        # Mock database config
        self.mock_config = Mock(spec=DatabaseConfig)
        self.mock_config.connection_string = "postgresql://test:test@localhost/test"

        # Create DatabaseMethods instance with mocked dependencies
        with patch("agr_curation_api.db_methods.create_engine"), patch("agr_curation_api.db_methods.sessionmaker"):
            self.db_methods = DatabaseMethods(self.mock_config)

    def test_empty_search_pattern_returns_empty_list(self):
        """Test that empty search pattern returns empty list."""
        result = self.db_methods.search_entities(entity_type="gene", search_pattern="", taxon_curie="NCBITaxon:7227")
        self.assertEqual(result, [])

    @patch("agr_curation_api.db_methods.DatabaseMethods._create_session")
    def test_gene_fuzzy_search_includes_synonyms_by_default(self, mock_session_factory):
        """Test that gene search includes synonyms by default."""
        # Mock session and execute
        mock_session = MagicMock()
        mock_session_factory.return_value = mock_session

        # Mock query results for tiered search (exact, prefix, contains)
        # Tier 1 (exact): finds 'rut'
        # Tier 2 (prefix): finds 'rutabaga'
        # Tier 3 (contains): no additional results
        mock_execute = MagicMock()
        mock_execute.fetchall.side_effect = [
            [("FB:FBgn0003301", False, "rut", "exact", 1, None, False)],  # Exact match
            [("FB:FBgn0003301", False, "rutabaga", "starts_with", 2, None, False)],  # Prefix match
            [],  # Contains match (no additional results)
        ]
        mock_session.execute.return_value = mock_execute

        result = self.db_methods.search_entities(
            entity_type="gene", search_pattern="rut", taxon_curie="NCBITaxon:7227", include_synonyms=True
        )

        # Verify results structure
        self.assertEqual(len(result), 2)
        self.assertEqual(result[0]["entity_curie"], "FB:FBgn0003301")
        self.assertEqual(result[0]["entity"], "rut")
        self.assertEqual(result[0]["match_type"], "exact")
        self.assertEqual(result[0]["relevance"], 1)

        # Verify session was used correctly (3 queries for tiered search)
        self.assertEqual(mock_session.execute.call_count, 3)
        mock_session.close.assert_called_once()

    @patch("agr_curation_api.db_methods.DatabaseMethods._create_session")
    def test_allele_fuzzy_search_works(self, mock_session_factory):
        """Test that allele entity search works correctly."""
        mock_session = MagicMock()
        mock_session_factory.return_value = mock_session

        # Tiered search: no exact, finds prefix, no contains
        mock_execute = MagicMock()
        mock_execute.fetchall.side_effect = [
            [],  # Exact match (no results)
            [("FB:FBal0014878", False, "Adcy1<sup>rut-1</sup>", "starts_with", 2, None, False)],  # Prefix match
            [],  # Contains match (no additional results)
        ]
        mock_session.execute.return_value = mock_execute

        result = self.db_methods.search_entities(
            entity_type="allele", search_pattern="Adcy1", taxon_curie="NCBITaxon:7227"
        )

        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["entity_curie"], "FB:FBal0014878")
        self.assertEqual(result[0]["match_type"], "starts_with")

    @patch("agr_curation_api.db_methods.DatabaseMethods._create_session")
    def test_agm_fuzzy_search_works(self, mock_session_factory):
        """Test that AGM entity search works correctly."""
        mock_session = MagicMock()
        mock_session_factory.return_value = mock_session

        # Tiered search: finds exact, no prefix/contains needed
        mock_execute = MagicMock()
        mock_execute.fetchall.side_effect = [
            [("ZFIN:ZDB-FISH-123", False, "wild type", "exact", 1, None, False)],  # Exact match
            [],  # Prefix match (not executed due to limit reached)
            [],  # Contains match (not executed due to limit reached)
        ]
        mock_session.execute.return_value = mock_execute

        result = self.db_methods.search_entities(
            entity_type="agm", search_pattern="wild type", taxon_curie="NCBITaxon:7955"
        )

        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["entity_curie"], "ZFIN:ZDB-FISH-123")

    @patch("agr_curation_api.db_methods.DatabaseMethods._create_session")
    def test_exclude_synonyms_flag_works(self, mock_session_factory):
        """Test that include_synonyms=False excludes synonyms."""
        mock_session = MagicMock()
        mock_session_factory.return_value = mock_session

        # Tiered search: finds exact match
        mock_execute = MagicMock()
        mock_execute.fetchall.side_effect = [
            [("FB:FBgn0003301", False, "Adcy1", "exact", 1, None, False)],  # Exact match
            [],  # Prefix match (not executed due to limit reached)
            [],  # Contains match (not executed due to limit reached)
        ]
        mock_session.execute.return_value = mock_execute

        result = self.db_methods.search_entities(
            entity_type="gene", search_pattern="Adcy1", taxon_curie="NCBITaxon:7227", include_synonyms=False
        )

        # Verify query was called (synonyms would be excluded in SQL)
        self.assertEqual(len(result), 1)
        self.assertGreaterEqual(mock_session.execute.call_count, 1)

        # When include_synonyms=False, the synonym annotation type is not searched
        call_args = mock_session.execute.call_args_list[0]  # Check first call (exact match)
        annotation_types = call_args[0][1]["annotation_types"]
        self.assertNotIn("GeneSynonymSlotAnnotation", annotation_types)
        self.assertIn("GeneSymbolSlotAnnotation", annotation_types)

    @patch("agr_curation_api.db_methods.DatabaseMethods._create_session")
    def test_limit_parameter_works(self, mock_session_factory):
        """Test that limit parameter restricts results."""
        mock_session = MagicMock()
        mock_session_factory.return_value = mock_session

        # Tiered search: exact finds 2, prefix finds 3, total=5 (limit respected)
        mock_execute = MagicMock()
        mock_execute.fetchall.side_effect = [
            [(f"FB:FBgn{i:08d}", False, f"gene{i}", "exact", 1, None, False) for i in range(2)],  # Exact: 2 results
            [(f"FB:FBgn{i:08d}", False, f"gene{i}", "starts_with", 2, None, False) for i in range(2, 5)],  # Prefix: 3 results
            [],  # Contains (not needed, limit reached at 5)
        ]
        mock_session.execute.return_value = mock_execute

        result = self.db_methods.search_entities(
            entity_type="gene", search_pattern="gene", taxon_curie="NCBITaxon:7227", limit=5
        )

        # Verify results returned respect limit
        self.assertEqual(len(result), 5)

    @patch("agr_curation_api.db_methods.DatabaseMethods._create_session")
    def test_relevance_ordering_in_results(self, mock_session_factory):
        """Test that results include relevance scoring."""
        mock_session = MagicMock()
        mock_session_factory.return_value = mock_session

        # Mock results with different relevance scores
        mock_session.execute.return_value.fetchall.return_value = [
            ("FB:FBgn0001", False, "rut", "exact", 1, None, False),
            ("FB:FBgn0001", False, "rutabaga", "starts_with", 2, None, False),
            ("FB:FBgn0002", False, "scrutinize", "contains", 3, None, False),
        ]

        result = self.db_methods.search_entities(entity_type="gene", search_pattern="rut", taxon_curie="NCBITaxon:7227")

        # Verify relevance scores are in results
        self.assertEqual(result[0]["relevance"], 1)  # exact
        self.assertEqual(result[1]["relevance"], 2)  # starts_with
        self.assertEqual(result[2]["relevance"], 3)  # contains

        # Verify match types
        self.assertEqual(result[0]["match_type"], "exact")
        self.assertEqual(result[1]["match_type"], "starts_with")
        self.assertEqual(result[2]["match_type"], "contains")

    @patch("agr_curation_api.db_methods.DatabaseMethods._create_session")
    def test_unsupported_entity_type_raises_error(self, mock_session_factory):
        """Test that unsupported entity types raise AGRAPIError."""
        mock_session = MagicMock()
        mock_session_factory.return_value = mock_session

        with self.assertRaises(AGRAPIError) as context:
            self.db_methods.search_entities(
                entity_type="invalid_type", search_pattern="test", taxon_curie="NCBITaxon:7227"
            )

        self.assertIn("Unsupported entity_type", str(context.exception))

    @patch("agr_curation_api.db_methods.DatabaseMethods._create_session")
    def test_database_error_handling(self, mock_session_factory):
        """Test that database errors are caught and re-raised as AGRAPIError."""
        mock_session = MagicMock()
        mock_session_factory.return_value = mock_session

        # Simulate database error
        mock_session.execute.side_effect = Exception("Database connection failed")

        with self.assertRaises(AGRAPIError) as context:
            self.db_methods.search_entities(entity_type="gene", search_pattern="test", taxon_curie="NCBITaxon:7227")

        self.assertIn("Database query failed", str(context.exception))

        # Verify session was closed even after error
        mock_session.close.assert_called_once()

    @patch("agr_curation_api.db_methods.DatabaseMethods._create_session")
    def test_case_insensitive_search(self, mock_session_factory):
        """Test that search is case-insensitive."""
        mock_session = MagicMock()
        mock_session_factory.return_value = mock_session

        # Tiered search: all 3 results found in exact match tier
        mock_execute = MagicMock()
        mock_execute.fetchall.side_effect = [
            [  # Exact match tier
                ("FB:FBgn0003301", False, "rut", "exact", 1, None, False),
                ("FB:FBgn0003301", False, "RUT", "exact", 1, None, False),
                ("FB:FBgn0003301", False, "Rut", "exact", 1, None, False),
            ],
            [],  # Prefix match (not needed)
            [],  # Contains match (not needed)
        ]
        mock_session.execute.return_value = mock_execute

        result = self.db_methods.search_entities(
            entity_type="gene", search_pattern="rut", taxon_curie="NCBITaxon:7227"  # lowercase
        )

        # Verify all case variations are found
        self.assertEqual(len(result), 3)

        # Verify search was uppercased in parameters (check first call)
        call_args = mock_session.execute.call_args_list[0]
        params = call_args[0][1]
        self.assertEqual(params["search_exact"], "RUT")  # Uppercase

    @patch("agr_curation_api.db_methods.DatabaseMethods._create_session")
    def test_synonyms_searched_by_default(self, mock_session_factory):
        """Test that the synonym annotation type is searched when include_synonyms is left at its default."""
        mock_session = MagicMock()
        mock_session_factory.return_value = mock_session
        mock_session.execute.return_value.fetchall.return_value = []

        self.db_methods.search_entities(entity_type="gene", search_pattern="rut", taxon_curie="NCBITaxon:7227")

        annotation_types = mock_session.execute.call_args_list[0][0][1]["annotation_types"]
        self.assertIn("GeneSynonymSlotAnnotation", annotation_types)

    @patch("agr_curation_api.db_methods.DatabaseMethods._create_session")
    def test_obsolete_and_internal_entities_kept_by_default(self, mock_session_factory):
        """Test that without the exclude flags no entity-level filter is added."""
        mock_session = MagicMock()
        mock_session_factory.return_value = mock_session
        mock_session.execute.return_value.fetchall.return_value = []

        self.db_methods.search_entities(entity_type="gene", search_pattern="unc-2", taxon_curie="NCBITaxon:6239")

        for call in mock_session.execute.call_args_list:
            sql_text = str(call[0][0])
            self.assertNotIn("be.obsolete = false", sql_text)
            self.assertNotIn("be.internal = false", sql_text)
            self.assertNotIn("curie_prefix", call[0][1])

    @patch("agr_curation_api.db_methods.DatabaseMethods._create_session")
    def test_exclude_obsolete_and_internal_filter_on_the_entity(self, mock_session_factory):
        """Test that exclude_obsolete and exclude_internal filter every tier on the entity, not on the name."""
        mock_session = MagicMock()
        mock_session_factory.return_value = mock_session
        mock_session.execute.return_value.fetchall.return_value = []

        self.db_methods.search_entities(
            entity_type="gene",
            search_pattern="unc-2",
            taxon_curie="NCBITaxon:6239",
            exclude_obsolete=True,
            exclude_internal=True,
        )

        self.assertEqual(mock_session.execute.call_count, 3)
        for call in mock_session.execute.call_args_list:
            sql_text = str(call[0][0])
            self.assertIn("be.obsolete = false", sql_text)
            self.assertIn("be.internal = false", sql_text)

    @patch("agr_curation_api.db_methods.DatabaseMethods._create_session")
    def test_curie_prefix_filter_escapes_like_wildcards(self, mock_session_factory):
        """Test that curie_prefix filters every tier on the CURIE start, with its LIKE wildcards escaped."""
        mock_session = MagicMock()
        mock_session_factory.return_value = mock_session
        mock_session.execute.return_value.fetchall.return_value = []

        self.db_methods.search_entities(
            entity_type="allele", search_pattern="ayIs1", taxon_curie="NCBITaxon:6239", curie_prefix="WB:WB_Tg%"
        )

        for call in mock_session.execute.call_args_list:
            self.assertIn("be.primaryexternalid LIKE :curie_prefix", str(call[0][0]))
            self.assertEqual(call[0][1]["curie_prefix"], "WB:WB\\_Tg\\%%")

    @patch("agr_curation_api.db_methods.DatabaseMethods._create_session")
    def test_symbol_and_entity_obsolete_returned(self, mock_session_factory):
        """Test that a synonym match returns the entity's current symbol, and that the entity's own obsolete
        flag is returned in entity_is_obsolete while is_obsolete keeps reporting the matched name."""
        mock_session = MagicMock()
        mock_session_factory.return_value = mock_session
        mock_session.execute.return_value.fetchall.side_effect = [
            [("WB:WBGene00006765", False, "unc-21", "exact", 1, "unc-29", False)],
            [("WB:WBGene00007930", False, "C34D1.20", "starts_with", 2, "C34D1.2", True)],
            [],
        ]

        result = self.db_methods.search_entities(entity_type="gene", search_pattern="unc-21", taxon_curie="NCBITaxon:6239")

        self.assertEqual(result[0]["entity"], "unc-21")
        self.assertEqual(result[0]["symbol"], "unc-29")
        self.assertFalse(result[0]["entity_is_obsolete"])
        self.assertEqual(result[1]["symbol"], "C34D1.2")
        self.assertFalse(result[1]["is_obsolete"])
        self.assertTrue(result[1]["entity_is_obsolete"])

    @patch("agr_curation_api.db_methods.DatabaseMethods._create_session")
    def test_later_tiers_skipped_once_limit_reached(self, mock_session_factory):
        """Test that the prefix and contains tiers do not run when the exact tier fills the limit."""
        mock_session = MagicMock()
        mock_session_factory.return_value = mock_session
        mock_session.execute.return_value.fetchall.return_value = [
            ("WB:WBGene00006742", False, "unc-2", "exact", 1, "unc-2", False),
        ]

        result = self.db_methods.search_entities(
            entity_type="gene", search_pattern="unc-2", taxon_curie="NCBITaxon:6239", limit=1
        )

        self.assertEqual(len(result), 1)
        self.assertEqual(mock_session.execute.call_count, 1)

    @patch("agr_curation_api.db_methods.DatabaseMethods._create_session")
    def test_agm_aliases_search_affected_genomic_models(self, mock_session_factory):
        """Test that 'strain' searches the AGM names."""
        mock_session = MagicMock()
        mock_session_factory.return_value = mock_session
        mock_session.execute.return_value.fetchall.return_value = []

        self.db_methods.search_entities(entity_type="strain", search_pattern="CB48", taxon_curie="NCBITaxon:6239")

        params = mock_session.execute.call_args_list[0][0][1]
        self.assertIn("AgmFullNameSlotAnnotation", params["annotation_types"])
        self.assertEqual(params["symbol_type"], "AgmFullNameSlotAnnotation")
        self.assertIn("singleagm_id", str(mock_session.execute.call_args_list[0][0][0]))

    def _annotation_types_searched(self, mock_session_factory, **kwargs):
        """Run a search on a mocked session and return the annotation types of its first query."""
        mock_session = MagicMock()
        mock_session_factory.return_value = mock_session
        mock_session.execute.return_value.fetchall.return_value = []
        self.db_methods.search_entities(**kwargs)
        return mock_session.execute.call_args_list[0][0][1]["annotation_types"]

    @patch("agr_curation_api.db_methods.DatabaseMethods._create_session")
    def test_gene_search_matches_all_names_by_default(self, mock_session_factory):
        """Test that without symbol_only a gene search matches symbol, systematic name, full name and synonyms."""
        annotation_types = self._annotation_types_searched(
            mock_session_factory, entity_type="gene", search_pattern="daf-1", taxon_curie="NCBITaxon:6239"
        )
        self.assertEqual(
            list(annotation_types),
            [
                "GeneSymbolSlotAnnotation",
                "GeneSystematicNameSlotAnnotation",
                "GeneFullNameSlotAnnotation",
                "GeneSynonymSlotAnnotation",
            ],
        )

    @patch("agr_curation_api.db_methods.DatabaseMethods._create_session")
    def test_symbol_only_gene_search_skips_full_and_systematic_names(self, mock_session_factory):
        """Test that symbol_only keeps "daf-1" from matching din-1 through its full name "DAF-12 Interacting ..."."""
        annotation_types = self._annotation_types_searched(
            mock_session_factory,
            entity_type="gene",
            search_pattern="daf-1",
            taxon_curie="NCBITaxon:6239",
            symbol_only=True,
        )
        self.assertEqual(list(annotation_types), ["GeneSymbolSlotAnnotation", "GeneSynonymSlotAnnotation"])

    @patch("agr_curation_api.db_methods.DatabaseMethods._create_session")
    def test_symbol_only_without_synonyms_matches_the_symbol_alone(self, mock_session_factory):
        """Test that symbol_only with include_synonyms=False matches nothing but the current symbol."""
        annotation_types = self._annotation_types_searched(
            mock_session_factory,
            entity_type="gene",
            search_pattern="daf-1",
            taxon_curie="NCBITaxon:6239",
            symbol_only=True,
            include_synonyms=False,
        )
        self.assertEqual(list(annotation_types), ["GeneSymbolSlotAnnotation"])

    @patch("agr_curation_api.db_methods.DatabaseMethods._create_session")
    def test_symbol_only_allele_search_skips_the_full_name(self, mock_session_factory):
        """Test that symbol_only drops the allele full name, which is searched along with the synonyms."""
        annotation_types = self._annotation_types_searched(
            mock_session_factory,
            entity_type="allele",
            search_pattern="e1370",
            taxon_curie="NCBITaxon:6239",
            symbol_only=True,
        )
        self.assertEqual(list(annotation_types), ["AlleleSymbolSlotAnnotation", "AlleleSynonymSlotAnnotation"])

    @patch("agr_curation_api.db_methods.DatabaseMethods._create_session")
    def test_symbol_only_agm_search_matches_the_full_name_not_secondary_ids(self, mock_session_factory):
        """Test that symbol_only matches an AGM on its full name, which stands for its symbol, not on secondary IDs."""
        annotation_types = self._annotation_types_searched(
            mock_session_factory,
            entity_type="strain",
            search_pattern="CB48",
            taxon_curie="NCBITaxon:6239",
            symbol_only=True,
        )
        self.assertEqual(list(annotation_types), ["AgmFullNameSlotAnnotation", "AgmSynonymSlotAnnotation"])

    @patch("agr_curation_api.db_methods.DatabaseMethods._create_session")
    def test_results_ordered_by_curie_by_default(self, mock_session_factory):
        """Test that each tier is ordered, and cut at the limit, by CURIE unless order_by is given."""
        mock_session = MagicMock()
        mock_session_factory.return_value = mock_session
        mock_session.execute.return_value.fetchall.return_value = []

        self.db_methods.search_entities(entity_type="gene", search_pattern="daf-1", taxon_curie="NCBITaxon:6239")

        for call in mock_session.execute.call_args_list:
            sql_text = str(call[0][0])
            self.assertIn("ORDER BY primaryexternalid\n", sql_text)
            self.assertIn("ORDER BY b.primaryexternalid\n", sql_text)
            self.assertNotIn("UPPER(displaytext)", sql_text)

    @patch("agr_curation_api.db_methods.DatabaseMethods._create_session")
    def test_order_by_name_orders_and_cuts_each_tier_alphabetically(self, mock_session_factory):
        """Test that order_by='name' orders each tier, and picks the results kept at the limit, by matched name."""
        mock_session = MagicMock()
        mock_session_factory.return_value = mock_session
        mock_session.execute.return_value.fetchall.return_value = []

        self.db_methods.search_entities(
            entity_type="gene", search_pattern="daf-1", taxon_curie="NCBITaxon:6239", order_by="name"
        )

        self.assertEqual(mock_session.execute.call_count, 3)
        for call in mock_session.execute.call_args_list:
            sql_text = str(call[0][0])
            self.assertIn("ORDER BY UPPER(displaytext), displaytext, primaryexternalid\n                LIMIT :limit", sql_text)
            self.assertIn("ORDER BY UPPER(b.displaytext), b.displaytext, b.primaryexternalid", sql_text)

    @patch("agr_curation_api.db_methods.DatabaseMethods._create_session")
    def test_only_the_contains_tier_materializes_matching_names(self, mock_session_factory):
        """Test that a short prefix does not materialize every matching name on the exact and prefix tiers."""
        mock_session = MagicMock()
        mock_session_factory.return_value = mock_session
        mock_session.execute.return_value.fetchall.return_value = []

        self.db_methods.search_entities(entity_type="gene", search_pattern="d", taxon_curie="NCBITaxon:6239")

        sql_texts = [str(call[0][0]) for call in mock_session.execute.call_args_list]
        self.assertEqual(len(sql_texts), 3)
        self.assertNotIn("MATERIALIZED", sql_texts[0])
        self.assertNotIn("MATERIALIZED", sql_texts[1])
        self.assertIn("matching_slots AS MATERIALIZED", sql_texts[2])

    @patch("agr_curation_api.db_methods.DatabaseMethods._create_session")
    def test_unsupported_order_by_raises_error(self, mock_session_factory):
        """Test that an unknown order_by value is refused before any query runs."""
        mock_session = MagicMock()
        mock_session_factory.return_value = mock_session

        with self.assertRaises(AGRAPIError) as context:
            self.db_methods.search_entities(
                entity_type="gene", search_pattern="daf-1", taxon_curie="NCBITaxon:6239", order_by="relevance; DROP"
            )

        self.assertIn("Unsupported order_by", str(context.exception))
        mock_session.execute.assert_not_called()


class TestSpeciesSearch(unittest.TestCase):
    """Test suite for search_species options."""

    def setUp(self):
        """Set up test fixtures."""
        self.mock_config = Mock(spec=DatabaseConfig)
        self.mock_config.connection_string = "postgresql://test:test@localhost/test"
        with patch("agr_curation_api.db_methods.create_engine"), patch("agr_curation_api.db_methods.sessionmaker"):
            self.db_methods = DatabaseMethods(self.mock_config)

    def _sql_of_search(self, mock_session_factory, **kwargs):
        """Run search_species on a mocked session and return its SQL text and the results."""
        mock_session = MagicMock()
        mock_session_factory.return_value = mock_session
        mock_session.execute.return_value.fetchall.return_value = [("NCBITaxon:6239", "Caenorhabditis elegans")]
        results = self.db_methods.search_species(**kwargs)
        return str(mock_session.execute.call_args[0][0]), results

    @patch("agr_curation_api.db_methods.DatabaseMethods._create_session")
    def test_species_search_unchanged_by_default(self, mock_session_factory):
        """Test that by default obsolete taxa are kept and no order is imposed, as before."""
        for species in ("Caenorhabditis", "NCBITaxon:623"):
            sql_text, results = self._sql_of_search(mock_session_factory, species=species)
            self.assertNotIn("obsolete", sql_text)
            self.assertNotIn("ORDER BY", sql_text)
            self.assertEqual(results, [{"curie": "NCBITaxon:6239", "name": "Caenorhabditis elegans"}])

    @patch("agr_curation_api.db_methods.DatabaseMethods._create_session")
    def test_species_search_excludes_obsolete_and_orders_by_name(self, mock_session_factory):
        """Test that exclude_obsolete and order_by='name' filter and order before the limit, by name and CURIE."""
        for species in ("Caenorhabditis", "NCBITaxon:623"):
            sql_text, _ = self._sql_of_search(
                mock_session_factory, species=species, exclude_obsolete=True, order_by="name"
            )
            self.assertIn("AND obsolete = false", sql_text)
            self.assertRegex(sql_text, r"ORDER BY UPPER\(name\), name, curie\s+LIMIT :limit")

    @patch("agr_curation_api.db_methods.DatabaseMethods._create_session")
    def test_species_search_unsupported_order_by_raises_error(self, mock_session_factory):
        """Test that an unknown order_by value is refused before any query runs."""
        mock_session = MagicMock()
        mock_session_factory.return_value = mock_session
        with self.assertRaises(AGRAPIError):
            self.db_methods.search_species("elegans", order_by="name; DROP")
        mock_session.execute.assert_not_called()


if __name__ == "__main__":
    unittest.main()
