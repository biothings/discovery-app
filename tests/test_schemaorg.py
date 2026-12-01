"""
Test DDEBaseSchemaLoader and SchemaAdapter version handling

This tests that SchemaAdapter correctly retrieves and sets DDE's stored schema.org version
onto the base schema loader, ensuring version consistency during validation.
"""
from unittest.mock import patch
import pytest
import logging
import requests


from discovery.registry import schemas
from discovery.registry.common import NoEntityError, RegistryError, ValidatedDict
from discovery.utils.indices import save_schema_index_meta, refresh
from discovery.utils.adapters import DDEBaseSchemaLoader, SchemaAdapter, get_latest_schema_org_version
from discovery.utils.update import monthly_schemaorg_update

from biothings_schema.dataload import BaseSchemaLoader
from biothings_schema.validator import SchemaValidationError

class TestDDEBaseSchemaLoader:
    def test_biothings_schema_compatibility(self):
        """Test that DDEBaseSchemaLoader is compatible with biothings_schema BaseSchemaLoader"""
        loader = DDEBaseSchemaLoader()

        # Verify it's an instance of BaseSchemaLoader
        assert isinstance(loader, BaseSchemaLoader)

        # Verify schema_org_version can be set as an attribute (for BaseSchemaLoader compatibility)
        # BaseSchemaLoader expects to be able to set this attribute
        loader.schema_org_version = "15.0"
        assert loader.schema_org_version == "15.0"

    def test_load_dde_schemas_method(self):
        """Test that load_dde_schemas method works"""
        loader = DDEBaseSchemaLoader(verbose=False)

        # Mock the schema data
        mock_schema = {
            "_id": "test_schema",
            "@context": {"test": "http://example.com"},
            "@graph": []
        }

        with patch('discovery.registry.schemas.get') as mock_get:
            # Create a mock
            schema_copy = mock_schema.copy()
            mock_get.return_value = schema_copy

            schema = loader.load_dde_schemas("test_schema")

            # Verify get was called with correct namespace
            mock_get.assert_called_once_with("test_schema")
            # Verify _id was removed
            assert "_id" not in schema
            # Verify other fields are present
            assert "@context" in schema
            assert "@graph" in schema

    def test_schema_adapter_accepts_version_parameter(self):
        """Test that SchemaAdapter accepts schema_org_version as a parameter"""

        # Create a simple test schema
        test_schema = {
            "@context": {"test": "http://example.org/test/"},
            "@graph": []
        }

        # SchemaAdapter should accept schema_org_version as a parameter
        adapter = SchemaAdapter(doc=test_schema, schema_org_version="15.0")

        # Verify the adapter was created successfully
        assert adapter is not None
        assert adapter._schema is not None

        # Verify the version was passed to the underlying schema parser
        assert hasattr(adapter._schema, 'base_schema_loader')
        assert adapter._schema.base_schema_loader.schema_org_version == "15.0"

    def test_schema_adapter_passes_version_to_parser(self):
        """
        Test that SchemaAdapter passes schema_org_version parameter to the underlying
        SchemaParser, which then sets it on the base_schema_loader.
        """

        # Create a simple test schema
        test_schema = {
            "@context": {"test": "http://example.org/test/"},
            "@graph": []
        }

        # Create loader
        loader = DDEBaseSchemaLoader()

        # Create SchemaAdapter with explicit version parameter
        adapter = SchemaAdapter(
            doc=test_schema,
            base_schema_loader=loader,
            schema_org_version="29.3"
        )

        # The version should be set on the loader by biothings_schema.Schema
        assert adapter._schema.base_schema_loader.schema_org_version == "29.3"

    def test_schema_validation_with_specific_version(self):
        """
        Test that SchemaAdapter correctly passes schema_org_version parameter
        to ensure biothings_schema uses the specified version for validation.
        """

        # Create a test schema that uses schema.org classes
        test_schema = {
            "@context": {
                "schema": "http://schema.org/",
                "test": "http://example.org/test/"
            },
            "@graph": [
                {
                    "@id": "test:TestClass",
                    "@type": "rdfs:Class",
                    "rdfs:label": "TestClass",
                    "rdfs:comment": "A test class for validation",
                    "rdfs:subClassOf": {
                        "@id": "schema:Thing"
                    }
                }
            ]
        }

        # Create a custom loader
        loader = DDEBaseSchemaLoader()

        # Create SchemaAdapter with explicit version parameter
        adapter = SchemaAdapter(
            doc=test_schema,
            base_schema_loader=loader,
            schema_org_version="15.0"
        )

        # Verify the adapter's underlying schema parser has access to the loader
        assert adapter._schema.base_schema_loader is loader

        # Verify that the version was passed through and set on the loader
        # This is what biothings_schema will use when validating
        schema_version = adapter._schema.base_schema_loader.schema_org_version
        assert schema_version == "15.0"


class TestSchemaOrgVersionIntegration:
    """Integration tests for schema.org version handling with real app data"""

    def test_add_schema_passes_version_correctly(self, ensure_test_data):
        """Test that adding a schema uses the stored schema.org version"""

        # Store a specific version
        test_version = "15.0"
        save_schema_index_meta({"schema_org_version": test_version})

        # Verify it was stored
        stored_version = schemas.get_stored_schema_org_version()
        assert stored_version == test_version

        # Now add a test schema - it should use this version internally
        test_namespace = "test_version_schema"
        test_url = "https://raw.githubusercontent.com/data2health/schemas/master/Dataset/CTSADataset.json"

        # Clean up if exists
        try:
            schemas.delete(test_namespace)
        except NoEntityError:
            pass

        try:
            # Add schema - this should internally create SchemaAdapter with schema_org_version
            count = schemas.add(namespace=test_namespace, url=test_url, user="test@example.com")
            assert count > 0, f"Schema should have classes, got count={count}"

            refresh()
            # Verify schema was added
            assert schemas.exists(test_namespace)

            # Verify the version hasn't changed
            assert schemas.get_stored_schema_org_version() == test_version

        finally:
            # Clean up
            try:
                schemas.delete(test_namespace)
            except NoEntityError:
                pass

    def test_version_stored_after_restore(self, ensure_test_data):
        """Test that schema.org version is stored after restore_from_file"""

        # After restore (via ensure_test_data fixture), version should be stored
        version = get_latest_schema_org_version()
        assert version is not None, "schema.org version should be stored after restore"
        assert isinstance(version, str), "version should be a string"
        assert "." in version, "version should follow format like '29.3'"

    def test_version_accessible_through_schema_get(self, ensure_test_data):
        """Test that schema.org version is accessible via schemas.get('schema')"""

        # Ensure the stored version matches what we expect from the core schema
        schema_doc = schemas.get("schema")
        assert schema_doc is not None
        assert hasattr(schema_doc, "meta")
        assert hasattr(schema_doc.meta, "version")

        version = schema_doc.meta.version
        assert version is not None

        # Update stored version to match schema version if they differ,
        # as previous tests might have changed the stored version
        save_schema_index_meta({"schema_org_version": version})

        # Should now match stored version
        stored_version = schemas.get_stored_schema_org_version()
        assert version == stored_version

    def test_schema_adapter_with_stored_version(self, ensure_test_data):
        """Test that SchemaAdapter works when passed the stored schema.org version"""

        stored_version = get_latest_schema_org_version()
        assert stored_version is not None

        # Create a test schema with all required fields
        test_schema = {
            "@context": {
                "schema": "http://schema.org/",
                "test": "http://example.org/test/",
                "rdfs": "http://www.w3.org/2000/01/rdf-schema#"
            },
            "@graph": [
                {
                    "@id": "test:TestClass",
                    "@type": "rdfs:Class",
                    "rdfs:label": "TestClass",
                    "rdfs:comment": "A test class for validation",
                    "rdfs:subClassOf": {"@id": "schema:Thing"}
                }
            ]
        }

        # Pass the stored version explicitly to SchemaAdapter
        adapter = SchemaAdapter(doc=test_schema, schema_org_version=stored_version)

        # Verify the adapter's loader has the version set
        assert adapter._schema.base_schema_loader.schema_org_version == stored_version

    def test_add_schema_with_schema_org_inheritance(self, ensure_test_data):
        """Test adding a schema that inherits from schema.org classes"""

        # Ensure schema.org core is loaded
        if not schemas.exists("schema"):
            schemas.add_core()

        # Verify schema.org classes exist (means version is working)
        assert schemas.exists("schema")

        # Verify we can get a schema.org class
        thing_class = schemas.get_class("schema", "schema:Thing", raise_on_error=False)
        assert thing_class is not None, "schema:Thing should exist"

        # Verify added schemas can reference schema.org
        # BTS schema should exist from test setup or we add it
        if not schemas.exists("bts"):
            bts_url = "https://raw.githubusercontent.com/data2health/schemas/biothings/biothings/biothings_curie.jsonld"
            schemas.add(namespace="bts", url=bts_url, user="test@example.com")
            # new classes are not searchable until the index refreshes (~1s),
            # and get_classes() searches, so without this it can see 0 classes
            refresh()

        bts_classes = list(schemas.get_classes("bts"))
        assert len(bts_classes) > 0

        # Check that at least one class has schema.org in parent classes
        has_schema_parent = False
        for cls in bts_classes:
            parent_classes = cls.get("parent_classes", [])
            if any(pc.startswith("schema:") for line in parent_classes for pc in line):
                has_schema_parent = True
                break

        assert has_schema_parent, "BTS classes should inherit from schema.org"

    def test_version_persists_across_operations(self, ensure_test_data):
        """Test that schema.org version persists across schema operations"""

        # Get initial version
        initial_version = schemas.get_stored_schema_org_version()
        assert initial_version is not None

        # Version should still be the same
        current_version = schemas.get_stored_schema_org_version()
        assert current_version == initial_version

    def test_add_core_with_explicit_version(self, ensure_test_data):
        """Test add_core with an explicit schema_org_version argument.

        This ensures the code path where schema_org_version is provided
        (not None) works correctly without a NameError.
        """
        # Use a known valid version
        explicit_version = "29.0"

        # Call add_core with explicit version and update=True to force re-add
        schemas.add_core(update=True, schema_org_version=explicit_version)

        # refresh()

        # Verify schema.org was added
        assert schemas.exists("schema")

        # Verify classes were loaded
        schema_classes = list(schemas.get_classes("schema"))
        assert len(schema_classes) > 0, "schema.org should have classes"

        # Verify schema:Thing exists (a fundamental schema.org class)
        thing_class = schemas.get_class("schema", "schema:Thing", raise_on_error=False)
        assert thing_class is not None, "schema:Thing should exist"


@pytest.mark.monthly
class TestMonthlySchemaOrgUpdate:
    """Tests for the monthly schema.org update functionality"""

    def test_dryrun_validation(self, ensure_schema_org):
        """Test that dry-run validation works without modifying data"""

        # Get current class count (schema.org loaded via fixture)
        initial_classes = list(schemas.get_classes("schema"))
        initial_count = len(initial_classes)

        # Run dry-run validation
        class_count = schemas._add_schema_class(None, "schema", dryrun=True)

        # Verify dry-run returns class count
        assert class_count > 0, "Dry-run should return number of validated classes"

        # Verify no classes were modified (count should be same)
        final_classes = list(schemas.get_classes("schema"))
        assert len(final_classes) == initial_count, "Dry-run should not modify existing classes"

    def test_monthly_update_skips_when_current(self, ensure_test_data):
        """Test that monthly update skips when already at latest version"""

        # Set stored version to match latest available
        latest_version = get_latest_schema_org_version()
        save_schema_index_meta({"schema_org_version": latest_version})

        # Verify versions match
        stored_version = schemas.get_stored_schema_org_version()
        assert stored_version == latest_version

        # Run monthly update - should skip since versions match
        monthly_schemaorg_update()

        # Version should remain unchanged
        assert schemas.get_stored_schema_org_version() == latest_version

    def test_monthly_update_repairs_missing_classes_despite_matching_version(self, ensure_schema_org, es_client):
        """
        Regression test.

        If the schema.org class documents are wiped (e.g. an index reset
        or partial restore) but the stored version metadata is left
        untouched, a version-only check would wrongly conclude schema.org
        is already up to date and skip reloading it - leaving every
        namespace that inherits from schema.org with broken ancestry
        lookups (404s). exists("schema") must catch this independently
        of the version check, and the monthly job must repair it.
        """
        # Establish a known-good baseline: version stored, classes present
        latest_version = get_latest_schema_org_version()
        save_schema_index_meta({"schema_org_version": latest_version})
        assert schemas.exists("schema")

        # Simulate the failure mode: classes gone, version metadata intact
        schemas.delete_classes("schema")
        es_client.indices.refresh(index="discover_schema_class")

        assert schemas.get_stored_schema_org_version() == latest_version, (
            "version metadata should be untouched by the simulated wipe"
        )
        assert not schemas.exists("schema"), (
            "exists('schema') must detect the missing classes even though "
            "the stored version still matches latest"
        )

        # The monthly job must repair this instead of skipping
        monthly_schemaorg_update()
        es_client.indices.refresh(index="discover_schema_class")

        assert schemas.exists("schema")
        schema_classes = list(schemas.get_classes("schema"))
        assert len(schema_classes) > 0, "schema.org classes should be reloaded"

        thing_class = schemas.get_class("schema", "schema:Thing", raise_on_error=False)
        assert thing_class is not None, "schema:Thing should exist after repair"

    def test_monthly_update_bug_reproduces_without_exists_check(self, ensure_schema_org, es_client):
        """
        Negative counterpart to the regression test above.

        Simulates the pre-PR-420 guard, which only compared version
        strings and never checked whether the schema.org classes were
        actually indexed. We patch schemas.exists() to always report
        True at the gate in monthly_schemaorg_update() - exactly what
        the old "current_version == latest_version: return" logic
        amounted to - and confirm that under that (buggy) condition the
        job wrongly skips the reload, leaving schema.org classes missing.

        If this test ever starts failing, the exists("schema") gate in
        monthly_schemaorg_update() has likely been refactored away from
        this call path, and this test needs to be updated alongside it.
        """
        # Establish a known-good baseline: version stored, classes present
        latest_version = get_latest_schema_org_version()
        save_schema_index_meta({"schema_org_version": latest_version})
        assert schemas.exists("schema")

        # Simulate the failure mode: classes gone, version metadata intact
        schemas.delete_classes("schema")
        es_client.indices.refresh(index="discover_schema_class")
        assert not schemas.exists("schema")  # real check correctly sees the wipe

        try:
            # Simulate the OLD buggy guard: pretend exists() always says
            # "yes", i.e. only the version string was ever consulted
            with patch("discovery.registry.schemas.exists", return_value=True):
                monthly_schemaorg_update()

            # Bug reproduced: the job skipped the repair because the
            # (patched) guard never reported the classes as missing
            assert not schemas.exists("schema"), (
                "expected the update to have been skipped under the old "
                "version-only check, leaving schema.org classes still missing"
            )
        finally:
            # Repair for real using the actual (unpatched) guard so we
            # don't leave the session-scoped schema.org fixture broken
            # for tests that run after this one.
            monthly_schemaorg_update()
            es_client.indices.refresh(index="discover_schema_class")
            assert schemas.exists("schema")

    def test_monthly_update_validates_before_update(self, ensure_test_data):
        """Test that monthly update performs validation before updating"""

        # Store a fake old version to trigger update attempt
        save_schema_index_meta({"schema_org_version": "23.9"})

        # Get initial state
        initial_version = schemas.get_stored_schema_org_version()
        assert initial_version == "23.9"

        # Run monthly update
        monthly_schemaorg_update()

        # Version should be updated to latest
        new_version = schemas.get_stored_schema_org_version()
        latest_version = get_latest_schema_org_version()
        assert new_version == latest_version, f"Expected {latest_version}, got {new_version}"

    def test_monthly_update_handles_registry_error(self, ensure_test_data):
        """Test that monthly update handles RegistryError during validation"""

        # Set an old version to trigger the update path
        save_schema_index_meta({"schema_org_version": "23.9"})

        # Mock _add_schema_class to raise RegistryError during dry-run
        with patch('discovery.utils.update._add_schema_class') as mock_add:
            mock_add.side_effect = RegistryError("Validation failed: invalid schema")

            # Should not raise - error should be caught and logged
            monthly_schemaorg_update()

            # Verify dry-run was attempted
            mock_add.assert_called_once()
            # Verify dryrun=True was passed
            call_kwargs = mock_add.call_args[1]
            assert call_kwargs.get('dryrun') is True

        # Version should remain unchanged (update was aborted)
        assert schemas.get_stored_schema_org_version() == "23.9"

    def test_monthly_update_logs_status_code_when_present(self, ensure_test_data, caplog):
        """Test that monthly update logs status_code if present on error"""

        # Set an old version to trigger the update path
        save_schema_index_meta({"schema_org_version": "23.0"})

        with caplog.at_level(logging.ERROR):
            with patch('discovery.utils.update._add_schema_class') as mock_add:
                error = RegistryError("HTTP error occurred")
                error.status_code = 404
                mock_add.side_effect = error
                monthly_schemaorg_update()

        # Verify status code is logged
        assert any("Status code: 404" in record.message for record in caplog.records)

    def test_monthly_update_exception_includes_traceback(self, caplog):
        """Test that logger.exception() captures full traceback at ERROR level"""

        # Set an old version to trigger the update path
        save_schema_index_meta({"schema_org_version": "23.0"})

        with caplog.at_level(logging.ERROR):
            with patch('discovery.utils.update._add_schema_class') as mock_add:
                mock_add.side_effect = RegistryError("Traceback test error")
                monthly_schemaorg_update()

        # logger.exception() logs at ERROR level with exc_info attached
        error_records = [r for r in caplog.records if r.levelno == logging.ERROR]
        exception_records = [r for r in error_records if r.exc_info is not None]
        assert len(exception_records) > 0, "logger.exception() should attach exc_info"
        assert exception_records[0].exc_info[0] is RegistryError

    def test_monthly_update_handles_attribute_error(self, caplog):
        """Test that monthly update handles AttributeError from schema class validation"""

        # Set an old version to trigger the update path
        save_schema_index_meta({"schema_org_version": "23.0"})

        with caplog.at_level(logging.ERROR):
            with patch('discovery.utils.update._add_schema_class') as mock_add:
                # AttributeError is raised when cls.full_clean() fails in _add_schema_class
                mock_add.side_effect = AttributeError("'NoneType' object has no attribute 'name'")
                monthly_schemaorg_update()

        # Verify exception was caught and logged via logger.exception()
        error_records = [r for r in caplog.records if r.levelno == logging.ERROR]
        assert any("Validation failed" in r.message for r in error_records)
        exception_records = [r for r in error_records if r.exc_info is not None]
        assert len(exception_records) > 0, "logger.exception() should attach exc_info"
        assert exception_records[0].exc_info[0] is AttributeError

    def test_monthly_update_handles_update_failure(self, ensure_test_data, caplog):
        """
        Test that a failure during the real (post-validation) update is
        caught and logged instead of propagating uncaught.

        Regression coverage: schemas.add_core() used to be called with no
        try/except around it, so a failure mid-reload (e.g. an ES timeout)
        would escape monthly_schemaorg_update() entirely and be silently
        swallowed by the bare daemon thread that runs it in index.py.
        """
        # Set an old version so validation passes and the real update path runs
        save_schema_index_meta({"schema_org_version": "23.0"})

        with caplog.at_level(logging.ERROR):
            with patch('discovery.registry.schemas.add_core') as mock_add_core:
                mock_add_core.side_effect = RuntimeError("simulated ES failure mid-reload")
                monthly_schemaorg_update()  # must not raise

        # Verify the update was actually attempted (i.e. validation passed first)
        mock_add_core.assert_called_once()

        # Verify the failure was logged clearly, with traceback attached
        error_records = [r for r in caplog.records if r.levelno == logging.ERROR]
        assert any("Update failed" in r.message for r in error_records)
        exception_records = [r for r in error_records if r.exc_info is not None]
        assert len(exception_records) > 0, "logger.exception() should attach exc_info"
        assert exception_records[0].exc_info[0] is RuntimeError

        # store_schema_org_version() is only reached after add_core()
        # succeeds, so the pre-failure version must be left untouched
        assert schemas.get_stored_schema_org_version() == "23.0"

        # Version should remain unchanged (update was aborted)
        assert schemas.get_stored_schema_org_version() == "23.0"


class TestSchemaClassProvenance:
    """dct:provenance change notes are captured on class definitions (issue #209)"""

    NDE_SCHEMA_URL = "https://raw.githubusercontent.com/NIAID-Data-Ecosystem/nde-schemas/main/NDE_schema.jsonld"

    @staticmethod
    def _class_defs(class_extra=None, context_extra=None):
        doc = {
            "@context": {"schema": "http://schema.org/", "test": "http://example.org/test/", **(context_extra or {})},
            "@graph": [
                {
                    "@id": "test:TestClass",
                    "@type": "rdfs:Class",
                    "rdfs:label": "TestClass",
                    "rdfs:comment": "A test class for provenance capture",
                    "rdfs:subClassOf": {"@id": "schema:Thing"},
                    **(class_extra or {}),
                }
            ],
        }
        return {c["name"]: c for c in SchemaAdapter(doc).get_class_defs()}

    @pytest.mark.parametrize(
        "class_extra, context_extra, expected",
        [
            # dct prefix defined in @context, so the key is expanded to the full URI
            ({"dct:provenance": "Added property foo"}, {"dct": "http://purl.org/dc/terms/"}, "Added property foo"),
            # dct prefix not defined, so the key stays as written
            ({"dct:provenance": "Added property foo"}, None, "Added property foo"),
            # JSON-LD value object: only @value is kept
            (
                {"dcterms:provenance": {"@value": "Made bar required", "@language": "en"}},
                {"dcterms": "http://purl.org/dc/terms/"},
                "Made bar required",
            ),
        ],
    )
    def test_provenance_captured(self, class_extra, context_extra, expected):
        assert self._class_defs(class_extra, context_extra)["test:TestClass"]["provenance"] == expected

    def test_no_provenance(self):
        assert "provenance" not in self._class_defs()["test:TestClass"]

    def test_nde_schema_provenance(self):
        """Real-world schema: NDE sets dct:provenance on each of its classes"""
        doc = requests.get(self.NDE_SCHEMA_URL, timeout=30).json()
        # expected values come from the fetched file, so this keeps passing as NDE publishes new versions
        expected = {
            record["@id"]: record["dct:provenance"]
            for record in doc["@graph"]
            if record.get("@type") == "rdfs:Class" and "dct:provenance" in record
        }
        assert "nde:Dataset" in expected, "NDE schema no longer has dct:provenance on nde:Dataset"

        # NDE extends niaid/bioschemas classes the test ES doesn't fully have, so don't
        # raise on validation errors; this test is about provenance, not inheritance
        adapter = SchemaAdapter(doc, validator_options={"raise_on_validation_error": False})
        classes = {c["name"]: c for c in adapter.get_class_defs()}

        assert {name: c["provenance"] for name, c in classes.items() if "provenance" in c} == expected


class TestReindexClasses:
    """schemas.reindex_classes() rebuilds class docs from the stored schema docs."""

    NAMESPACE = "ctsa"  # the schema stored in dde_backup_simple.json
    CLASS_ID = "ctsa::bts:CTSADataset"
    INDEX = "discover_schema_class"

    def _set_legacy_parent_classes(self, es_client):
        """Write the old comma-joined string format onto an existing class doc."""
        es_client.update(
            index=self.INDEX,
            id=self.CLASS_ID,
            doc={"parent_classes": ["schema:Thing, schema:CreativeWork, schema:Dataset"]},
            refresh=True,
        )

    def _parent_classes(self, es_client):
        return es_client.get(index=self.INDEX, id=self.CLASS_ID)["_source"]["parent_classes"]

    def test_rebuilds_parent_classes_in_new_format(self, ensure_test_data, es_client):
        self._set_legacy_parent_classes(es_client)
        meta_before = dict(schemas.get_meta(self.NAMESPACE))

        result = schemas.reindex_classes([self.NAMESPACE])
        refresh()

        assert result["failed"] == {}
        assert result["reindexed"][self.NAMESPACE] > 0
        parent_classes = self._parent_classes(es_client)
        assert parent_classes, "rebuilt class should have parent classes"
        assert all(isinstance(line, list) for line in parent_classes), parent_classes
        assert parent_classes[0][0] == "schema:Thing"
        # the schema document itself (owner, url, timestamps) is not touched
        assert dict(schemas.get_meta(self.NAMESPACE)) == meta_before

    def test_dryrun_saves_nothing(self, ensure_test_data, es_client):
        self._set_legacy_parent_classes(es_client)
        try:
            result = schemas.reindex_classes([self.NAMESPACE], dryrun=True)
            refresh()

            assert result["failed"] == {}
            assert result["reindexed"][self.NAMESPACE] > 0
            assert self._parent_classes(es_client) == [
                "schema:Thing, schema:CreativeWork, schema:Dataset"
            ]
        finally:
            # don't leave the legacy format behind for other tests
            schemas.reindex_classes([self.NAMESPACE])
            refresh()

    def test_one_failure_does_not_stop_the_rest(self, ensure_test_data):
        result = schemas.reindex_classes(["does_not_exist", self.NAMESPACE])
        refresh()

        assert "does_not_exist" in result["failed"]
        assert self.NAMESPACE in result["reindexed"]


class TestAllowedValidationErrors:
    """
    ALLOWED_VALIDATION_ERRORS lets specific namespaces pass selected validation
    errors, e.g. cvisb schemas that define a shared property once per class.
    """

    NAMESPACE = "test-dup-labels"

    @staticmethod
    def _schema(extra_records=()):
        """test:creator is defined twice, once per class, with different descriptions."""
        return {
            "@context": {
                "schema": "http://schema.org/",
                "rdfs": "http://www.w3.org/2000/01/rdf-schema#",
                "rdf": "http://www.w3.org/1999/02/22-rdf-syntax-ns#",
                "test": "http://example.org/test/",
            },
            "@graph": [
                {"@id": "test:Book", "@type": "rdfs:Class", "rdfs:label": "Book",
                 "rdfs:comment": "A book.", "rdfs:subClassOf": {"@id": "schema:CreativeWork"}},
                {"@id": "test:Movie", "@type": "rdfs:Class", "rdfs:label": "Movie",
                 "rdfs:comment": "A movie.", "rdfs:subClassOf": {"@id": "schema:CreativeWork"}},
                {"@id": "test:creator", "@type": "rdf:Property", "rdfs:label": "creator",
                 "rdfs:comment": "Author of the book.",
                 "schema:domainIncludes": {"@id": "test:Book"},
                 "schema:rangeIncludes": {"@id": "schema:Text"}},
                {"@id": "test:creator", "@type": "rdf:Property", "rdfs:label": "creator",
                 "rdfs:comment": "Director of the movie.",
                 "schema:domainIncludes": {"@id": "test:Movie"},
                 "schema:rangeIncludes": {"@id": "schema:Text"}},
                *extra_records,
            ],
        }

    def _build(self, doc, namespace):
        return schemas._build_schema_adapter(
            ValidatedDict(doc), namespace, None, base_schema_loader=BaseSchemaLoader()
        )

    def test_cvisb_namespaces_allow_duplicate_labels(self):
        assert schemas.ALLOWED_VALIDATION_ERRORS["cvisb-dataset"] == {"dup_label"}
        assert schemas.ALLOWED_VALIDATION_ERRORS["cvisb-patient"] == {"dup_label"}

    def test_duplicate_labels_fail_for_other_namespaces(self):
        with pytest.raises(SchemaValidationError) as exc:
            self._build(self._schema(), self.NAMESPACE)
        assert exc.value.error_type == "dup_label"

    def test_allowed_namespace_keeps_per_class_property(self, monkeypatch):
        monkeypatch.setitem(schemas.ALLOWED_VALIDATION_ERRORS, self.NAMESPACE, {"dup_label"})
        classes = {c["name"]: c for c in self._build(self._schema(), self.NAMESPACE).get_classes(include_ref=False)}

        def creator(cls):
            return {p["curie"]: p for p in classes[cls]["properties"]}["test:creator"]["description"]

        assert creator("test:Book") == "Author of the book."
        assert creator("test:Movie") == "Director of the movie."
        assert classes["test:Book"]["parent_classes"] == [["schema:Thing", "schema:CreativeWork"]]

    def test_allowed_namespace_still_fails_on_other_errors(self, monkeypatch):
        monkeypatch.setitem(schemas.ALLOWED_VALIDATION_ERRORS, self.NAMESPACE, {"dup_label"})
        lowercase_class = {"@id": "test:badclass", "@type": "rdfs:Class", "rdfs:label": "badclass",
                           "rdfs:comment": "Not capitalized.", "rdfs:subClassOf": {"@id": "schema:Thing"}}
        with pytest.raises(SchemaValidationError) as exc:
            self._build(self._schema([lowercase_class]), self.NAMESPACE)
        assert exc.value.error_type == "invalid_class_label"
