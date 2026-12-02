"""
Schema Registry

Support core schemas from schema.org.
Support core extensions from google, datacite, etc.
Manage the relationship between schema class and main schema.

"""

import json
import logging
from datetime import datetime

import requests
from biothings_schema.dataload import construct_schemaorg_url

from discovery.model import Schema as ESSchemaFile
from discovery.model import SchemaClass as ESSchemaClass
from discovery.utils.adapters import SchemaAdapter
from discovery.utils.adapters import get_latest_schema_org_version
from discovery.utils.indices import get_schema_index_meta, save_schema_index_meta

from .common import ConflictError, NoEntityError, RegistryDocument, RegistryError, ValidatedDict

logger = logging.getLogger(__name__)

SCHEMAS = {
    "google": "https://raw.githubusercontent.com/data2health/schemas/master/Dataset/Google/Google.json",
    "datacite": "https://raw.githubusercontent.com/data2health/schemas/master/Dataset/DataCite/DataCite.json",
    "biomedical": "https://raw.githubusercontent.com/data2health/schemas/master/Dataset/BioMedical/BioMedicalDataset.json",
    "ctsa": "https://raw.githubusercontent.com/data2health/schemas/master/Dataset/CTSADataset.json",
    "n3c": "https://raw.githubusercontent.com/data2health/schemas/master/N3C/N3CDataset.json",
}

EXTENSION_OWNER = "cwu@scripps.edu"

# Validation errors (biothings_schema error_type) that are tolerated for
# specific namespaces, so these schemas can be registered, updated and
# reindexed as they are written. Every other validation error still fails.
#
# cvisb-dataset, cvisb-patient: each shared property (identifier, name, url,
# creator, ...) is defined once per class it applies to, with a class-specific
# description, marginality, etc. biothings_schema rejects repeated labels
# ("dup_label"), but builds each class with its own version of the property
# when the check is not enforced, which is the intended result.
ALLOWED_VALIDATION_ERRORS = {
    "cvisb-dataset": {"dup_label"},
    "cvisb-patient": {"dup_label"},
}

# ----------------
#    Helpers
# ----------------


def _build_schema_adapter(schema, namespace, schema_org_version, **kwargs):
    """Create the SchemaAdapter for a registered schema, enforcing validation."""
    # Namespaces in ALLOWED_VALIDATION_ERRORS are validated without stopping at
    # the first error; they fail only on errors outside their allowed types.
    allowed = ALLOWED_VALIDATION_ERRORS.get(namespace)
    if not allowed:
        return SchemaAdapter(schema, schema_org_version=schema_org_version, **kwargs)

    adapter = SchemaAdapter(
        schema,
        schema_org_version=schema_org_version,
        validator_options={"raise_on_validation_error": False},
        **kwargs,
    )
    errors = [err for err in adapter.validator.validation_errors if not err.warning]
    blocking = [err for err in errors if err.error_type not in allowed]
    if blocking:
        raise blocking[0]
    for err in errors:
        logger.warning('Allowed validation error in "%s" (%s): %s', namespace, err.error_type, err)
    return adapter


def _add_schema_class(schema, namespace, dryrun=False, schema_org_version=None):
    assert isinstance(schema, (ValidatedDict, type(None)))

    # set the stored schema.org version to load base schemas (unless overridden)
    if schema_org_version is None:
        schema_org_version = get_latest_schema_org_version()

    if schema is None and namespace == "schema":
        # handling "schema" namespace (from schema.org) differently
        # since it's the pre-loaded default base/core schema
        schema = SchemaAdapter(
            base_schema=["schema.org"],  # load only schema.org
            schema_org_version=schema_org_version,
        )
        # set defined class list as all schema.org classes
        schema._classes_defs = schema._schema.list_all_classes(include_base=True)
        schema_classes = schema.get_classes()
    else:
        try:
            schema = _build_schema_adapter(schema, namespace, schema_org_version)
            schema_classes = schema.get_classes(
                include_ref=False
            )  # only get those defined classes
        except Exception as exc:  # TODO not sure what could go wrong
            raise RegistryError(str(exc))

    # Save the new/updated classes first, then prune only the classes that
    # no longer exist in the new version. Since each class's _id is
    # deterministic (f"{namespace}::{prefix}:{label}"), re-saving a class
    # that already exists is a no-op upsert. This avoids ever leaving the
    # namespace with zero classes if saving fails partway through: nothing
    # is deleted until every new class has been saved successfully.
    saved_ids = []
    for schema_class in schema_classes:
        cls = ESSchemaClass(namespace=namespace, **schema_class)
        if dryrun:
            try:
                cls.full_clean()  # This validates all class fields
            except AttributeError:
                logger.error(f'Failed to validate "{cls.name}" class')
                logger.error(f"\n{json.dumps(schema_class, indent=2)}")
                raise
        else:
            cls.save()
            saved_ids.append(cls.meta.id)

    if dryrun:
        logger.info("This is a dryrun, no classes are actually saved or deleted")
    else:
        # remove classes that existed under this namespace previously but
        # are not part of the newly saved set (e.g. types removed upstream)
        delete_classes(namespace, exclude_ids=saved_ids)
        logger.debug(f'Stale "{namespace}" classes were pruned.')

    return len(schema_classes)


# ----------------
#    C R U D
# ----------------


def exists(anyid):
    """
    Check if a document exists by its _id or url field.
    """
    if not anyid:
        raise RegistryError("specify at least one condition.")

    if anyid == "schema":
        # core schema does not have file record
        # have to search schema class index instead
        search = ESSchemaClass.search()
        search = search.query("term", namespace="schema")
        return bool(search.count())

    # consider url and namespace as identifiers
    is_namepace = ESSchemaFile.exists(_id=anyid)
    is_url = ESSchemaFile.exists(_meta__url=anyid)

    return is_namepace or is_url


def add(namespace, url, user=None, doc=None, overwrite=False):
    """
    Add a schema record to schema index.
    Also add its schema class records to schema_class index.
    Return the number of classes contained in the schema.

    Because of the timestamp field, it's not gonna be straightforward
    to detect if the schema has changed, we have overwrite switch
    here instead of differentiating created, updated, or noop result.

    'user' assigns the owner and is required when registering a new
    namespace. When overwrite=True it is ignored: refreshing content must
    never reassign ownership, otherwise a slow url fetch leaves a window in
    which a concurrent transfer can be captured stale and written back.
    Use transfer_ownership to change the owner.
    """
    if not namespace or not isinstance(namespace, str):
        raise RegistryError("invalid namespace value")

    if not overwrite and exists(namespace):
        raise ConflictError(f"namespace {namespace} already exists.")

    if not url or not isinstance(url, str) or not url.startswith("http"):
        raise RegistryError("invalid url or protocol")

    if user is not None and not isinstance(user, str):
        raise RegistryError("user name is required")

    if not overwrite and not user:
        # only a new registration needs an owner; see docstring
        raise RegistryError("user name is required")

    if not doc:
        try:
            response = requests.get(url, timeout=10)
            response.raise_for_status()
            doc = response.json()
        except requests.RequestException as exc:
            registry_error = RegistryError(str(exc))
            # verify that the status code exists in the exception and set Registry_Error().status_code
            if exc.response.status_code:
                registry_error.status_code = exc.response.status_code
            raise registry_error
        except json.decoder.JSONDecodeError as exc:
            raise RegistryError(str(exc))

    if not isinstance(doc, dict):
        # can be more comprehensive
        # for example: checking @graph field
        registry_error = RegistryError("invalid document")
        registry_error.status_code = 499
        raise registry_error  # RegistryError("invalid document")
    else:  # wrap in read-only container
        doc = ValidatedDict(doc)

    current_date = datetime.now().astimezone()
    # if overwriting/updating a schema, we extract the schema's `date_created` value if available,
    # and the `last_updated` variable(for older datasources), to apply to the new schema index
    original_last_updated, original_date_created = None, None
    if overwrite:
        # compare with our existing schema to see if we should update
        update_schema = is_schema_updated(namespace, doc)
        if update_schema:
            meta_data = get_meta(namespace)
            if "date_created" in meta_data:
                original_date_created = meta_data.date_created
            if meta_data.last_updated:
                original_last_updated = meta_data.last_updated
            file = ESSchemaFile(**doc)
            file.meta.id = namespace
            # the document is rebuilt from the fetched content, so every
            # ownership field has to be carried over explicitly. A content
            # refresh does not reassign ownership (see transfer_ownership)
            # and must not erase the audit trail of a past transfer.
            file._meta.username = meta_data.get("username") or user
            if meta_data.get("previous_username"):
                file._meta.previous_username = meta_data.get("previous_username")
            if meta_data.get("owner_changed_ts"):
                file._meta.owner_changed_ts = meta_data.get("owner_changed_ts")
            file._meta.url = url
            file._meta.date_created = (
                original_date_created or original_last_updated or current_date
            )
            file._status.refresh_ts = current_date
            file._status.refresh_status = 299
            file._status.refresh_msg = "new version available and update successful"
            file.save()
            count = _add_schema_class(doc, namespace)
            return count
        else:
            return 0

    else:
        # case where it's first schema addition
        file = ESSchemaFile(**doc)
        file._meta.username = user
        file.meta.id = namespace
        file._meta.url = url
        file._meta.date_created = (
            original_date_created or original_last_updated or current_date
        )
        file.save()
        count = _add_schema_class(doc, namespace)
        return count


def get(namespace):
    """
    Retrieve a schema file.
    Example:

    >>> from discovery.registry import schemas
    >>> google = schemas.get('google')
    >>> google.keys()
    dict_keys(['_id', '@context', '@graph'])
    >>> google.meta.keys()
    dict_keys(['url', 'username', 'timestamp'])
    """

    if namespace == "schema":
        schema = RegistryDocument(_id="schema")
        # the version actually loaded into the class index, falling back
        # to the latest release if it was never stored
        version = get_stored_schema_org_version() or get_latest_schema_org_version()
        schema.meta.url = construct_schemaorg_url(version)
        schema.meta.version = version
        schema["$comment"] = "internally provided by biothings.schema"
        schema["@context"] = {"schema": "http://schema.org/"}
        return schema

    schema = ESSchemaFile.get(id=namespace, ignore=404)

    if schema:
        return RegistryDocument.wraps(schema)

    raise NoEntityError(f"schema '{namespace}' does not exist.")


def get_meta(namespace):
    """
    Retrieve a schema file's metadata.
    """
    schema = ESSchemaFile.get(id=namespace, ignore=404, _source="_meta")

    if schema:
        return RegistryDocument.wraps(schema).meta

    raise NoEntityError(f"schema '{namespace}' does not exist.")


def get_all(start=0, size=10, user=None, fields="_meta.url"):
    """
    Retrieve all schema files. See usage of fields parameter here:
    https://elasticsearch-py.readthedocs.io/en/latest/dsl.html#elasticsearch.dsl.Search.source

    List all ids:
    >>> list(schemas.get_all(size=None))
    [{'_id': 'google'}, {'_id': 'datacite'}, {'_id': 'biomedical'}, ... ]

    List first 3 urls:
    >>> list(s.meta['url'] for s in schemas.get_all(size=None))
    ['http...', ...]

    List full schema starting from hit 2 to 4:
    >>> ss = list(schemas.get_all(2, 2, fields=True))
    >>> ss[0].keys()
    dict_keys(['_id', '@context', '@graph'])
    """

    if user:
        search = ESSchemaFile.find(username=user)
    else:  # match_all
        search = ESSchemaFile.search()

    search = search.source(fields)

    if size:
        search = search[start : start + size]
    else:
        search.params(from_=start).scan()

    for hit in search:
        yield RegistryDocument.wraps(hit)


def update(namespace, user=None, url=None, doc=None):
    """
    Update the document or metadata associated with a namespace.
    Return the number of classes in this document.

    Cannot determine if there's substantial content updated.
    Timestamp will be updated as well.

    This never changes the registered owner, whatever 'user' is set to.
    Use transfer_ownership for that.
    """
    if not exists(namespace):
        raise NoEntityError(f"namespace '{namespace}'' does not exist.")
    try:
        count = add(namespace, url, user, doc, overwrite=True)
        if count == 0:
            schema = ESSchemaFile.get(id=namespace)
            schema._status.refresh_ts = datetime.now().astimezone()
            schema._status.refresh_status = 200
            schema._status.refresh_msg = "no need to update, already at latest version"
            schema.save(skip_ts=True)
            schema_classes = list(get_classes(namespace))
            return len(schema_classes)
        else:
            return count
    except RegistryError as exc:
        # respond to schema update error with an update to _status meta fields with error message
        schema = ESSchemaFile.get(id=namespace)
        if schema:
            # if exception is given error code, set it as the status code, else use default case 400
            if hasattr(exc, "status_code"):
                schema._status.refresh_status = exc.status_code
            else:
                schema._status.refresh_status = (
                    400  # default fail case to 400, if code is not passed
                )
            schema._status.refresh_ts = datetime.now().astimezone()
            schema._status.refresh_msg = str(exc)
            schema.save(skip_ts=True)
            return RegistryError


def is_schema_updated(namespace, current_doc):
    """
    Comparison method
    Compare existing schema with new schema doc to see if there is an updated version available.
    Return True the existing schema should be updated with new schema,
    else there is no change detected and we return False.
    """
    existing_doc = get(namespace)
    for key in current_doc:
        current_val = json.dumps(current_doc[key], sort_keys=True)
        existing_val = json.dumps(existing_doc.get(key), sort_keys=True)
        if current_val != existing_val:
            return True
    return False


def transfer_ownership(namespace, new_owner):
    """
    Change the registered owner (username) of a schema namespace.

    Ownership is deliberately decoupled from schema content: this never
    fetches the schema url and never touches the schema document body or its
    classes, a transfer cannot fail because the url is briefly
    unreachable and it raises on failure rather than recording the error in
    _status, so a caller cannot mistake a failed transfer for a successful
    one.

    The change is recorded in _meta.previous_username and
    _meta.owner_changed_ts. _meta.last_updated is deliberately left alone:
    because the content did not change, and it is the field used to compare an index
    against a backup.

    Return the previous owner. If new_owner already owns the namespace this
    is a no-op and the current owner is returned unchanged.
    """
    if not namespace or not isinstance(namespace, str):
        raise RegistryError("invalid namespace value")

    if not new_owner or not isinstance(new_owner, str):
        raise RegistryError("new owner is required")

    # realtime GET rather than exists(), which is search-backed and would
    # miss a namespace registered since the last index refresh
    schema = ESSchemaFile.get(id=namespace, ignore=404)
    if not schema:
        raise NoEntityError(f"namespace '{namespace}' does not exist.")

    previous_owner = schema._meta.username

    if previous_owner == new_owner:
        logger.info("namespace '%s' is already owned by %s.", namespace, new_owner)
        return previous_owner

    schema._meta.username = new_owner
    schema._meta.previous_username = previous_owner
    schema._meta.owner_changed_ts = datetime.now().astimezone()
    schema.save(skip_ts=True)  # content unchanged, do not move last_updated

    logger.info(
        "ownership of namespace '%s' changed: %s -> %s",
        namespace,
        previous_owner,
        new_owner,
    )
    return previous_owner


def delete(namespace):
    """
    Delete the schema file and its associated classes.
    Use delete_classes to change the class index only.
    Return the number of classes in this schema deleted.
    """
    schema = ESSchemaFile.get(id=namespace, ignore=404)

    if not schema:
        raise NoEntityError(f"schema {namespace} does not exist.")

    schema.delete()
    count = delete_classes(schema.meta.id)

    return count


# ----------------
#    Utilities
# ----------------


def total(user=None):
    """Return the total number of documents."""

    if user:
        search = ESSchemaFile.find(username=user)
    else:
        search = ESSchemaFile().search()

    return search.count()


def add_core(update=False, schema_org_version=None):
    """add schema.org main schema."""
    if not exists("schema") or update:
        # Use the latest schema.org version from biothings_schema when updating
        if schema_org_version is None:
            schema_org_version = get_latest_schema_org_version()
        _add_schema_class(None, "schema", schema_org_version=schema_org_version)
        store_schema_org_version()


def reindex_classes(namespaces=None, dryrun=False):
    # Rebuild the class index (discover_schema_class) from the schema documents
    # already stored in the schema index (discover_schema).

    # Use this after a change to how classes are built, for example the
    # "parent_classes" format change, so existing class documents pick it up.
    # Unlike update(), it does not fetch schema urls or compare versions, and it
    # does not change the schema documents themselves (owner, timestamps, etc.).
    # Classes are saved over their existing docs (same _id) before stale ones are
    # pruned, so a namespace is never left empty part way through.

    # namespaces: list of namespaces to rebuild. None rebuilds all of them,
    #             including the core "schema" namespace from schema.org.
    # dryrun:     validate every rebuilt class without saving or deleting anything.

    # Returns {"reindexed": {namespace: class_count}, "failed": {namespace: error}}.

    # Example:
    # >>> from discovery.registry import schemas
    # >>> schemas.reindex_classes(dryrun=True)
    # >>> schemas.reindex_classes()
    # >>> schemas.reindex_classes(["niaid"])

    # keep the schema.org version that is already loaded, so a reindex only
    # rebuilds classes and never upgrades schema.org as a side effect
    schema_org_version = get_stored_schema_org_version() or get_latest_schema_org_version()

    if namespaces is None:
        namespaces = ["schema"] + [
            doc.meta.id for doc in ESSchemaFile.search().source(False).scan()
        ]

    result = {"reindexed": {}, "failed": {}}
    for namespace in namespaces:
        try:
            if namespace == "schema":
                doc = None  # schema.org core is not stored, see _add_schema_class
            else:
                doc = get(namespace)
                doc.pop("_id", None)
                doc = ValidatedDict(doc)
            count = _add_schema_class(
                doc, namespace, dryrun=dryrun, schema_org_version=schema_org_version
            )
            result["reindexed"][namespace] = count
            logger.info(
                'Reindexed %s classes of "%s"%s.', count, namespace, " (dryrun)" if dryrun else ""
            )
        except Exception as exc:  # one failing schema should not stop the rest
            result["failed"][namespace] = str(exc) or type(exc).__name__
            logger.exception('Failed to reindex classes of "%s".', namespace)

    logger.info(
        "Class reindex complete: %s namespaces reindexed, %s failed.",
        len(result["reindexed"]),
        len(result["failed"]),
    )
    return result


def add_core_extension(schema, update=False):
    """add a widely used schema we know."""

    if schema not in SCHEMAS:
        raise RegistryError("extension schema not supported.")

    if not exists(schema) or update:
        add(schema, SCHEMAS[schema], EXTENSION_OWNER, overwrite=True)


def add_core_extensions(update=False):
    """add all common schemas we know."""
    for schema in SCHEMAS:
        add_core_extension(schema, update)


def get_classes(namespace, fields=None):
    """
    Find all classes under a certain schema namespace.
    Optionally specify what fields to return.

    Example:
    >>> klss = list(schemas.get_classes('bts'))
    >>> len(klss)
    70
    >>> klss[0].keys()
    dict_keys(['_id', 'namespace', 'name', 'uri', 'prefix', ...])

    # metadata is only associated to the main schema record
    >>> klss[0].meta
    {}

    """
    if not exists(namespace):
        raise NoEntityError(f"schema {namespace} does not exist.")

    search = ESSchemaClass.search().source(fields)
    search = search.filter("term", namespace=namespace)

    for hit in search.scan():
        yield RegistryDocument.wraps(hit)


def get_class(namespace, curie, raise_on_error=True):
    """Find a specific schema class."""

    _id = f"{namespace}::{curie}"
    klass = ESSchemaClass.get(id=_id, ignore=404)

    if klass:
        return RegistryDocument.wraps(klass)

    if raise_on_error:
        raise NoEntityError(f"schema class {_id} does not exist.")


def get_schema_org_property(property_label, raise_on_error=True):
    """
    Retrieve a specific property from schema.org class based on the given property label.
    If the property is not found, an exception is raised or None is returned based on the raise_on_error flag.
    """

    # Build the Elasticsearch query
    query = {
        "query": {
            "query_string": {
                "query": f"properties.label:{property_label}",
            }
        },
        "size": 1,
    }
    # Execute the search query
    search = ESSchemaClass.search()
    response = search.update_from_dict(query).execute()
    # Process the search results
    if response.hits.total.value > 0:
        # Assuming we want the first matching property
        hit = next(
            (
                prop_dict
                for prop_dict in response.hits[0]["properties"]
                if prop_dict["label"] == property_label
            ),
            None,
        )
        return hit.to_dict() if hasattr(hit, "to_dict") else hit

    if raise_on_error:
        raise NoEntityError(f"Property with label {property_label} does not exist.")
    else:
        return None


def delete_classes(namespace, exclude_ids=None):
    """
    Delete classes of the specified namespace.
    Operation only applies to the class index.

    If `exclude_ids` is given, only classes whose _id is NOT in that
    collection are deleted (used to prune stale classes after a reload
    without ever leaving the namespace empty). Otherwise all classes
    under the namespace are deleted.
    """
    search = ESSchemaClass.search()
    search = search.query("match", namespace=namespace)
    if exclude_ids:
        search = search.exclude("ids", values=list(exclude_ids))

    count = search.count()
    search.delete()

    logging.info("Deleted %s classes from namespace %s.", count, namespace)

    return count


def get_all_contexts():
    """
    Combine all schema contexts with best effort.
    Schemas can have conflicting context definitions.

    Example:
    {
        "schema": "http://schema.org/",
        "bts": "http://discovery.biothings.io/bts/",
        "rdf": "http://www.w3.org/1999/02/22-rdf-syntax-ns#",
        "rdfs": "http://www.w3.org/2000/01/rdf-schema#",
        "niaid": "https://discovery.biothings.io/view/niaid/",
        "outbreak": "https://discovery.biothings.io/view/outbreak/"
        ...
    }
    """
    # retrieve the context from each schema file
    contexts = ESSchemaFile.gather_field("@context")

    # do this last to make sure it's not override
    contexts.update(schema="http://schema.org/")
    # may need to add other core schema contexts

    return {k: v for k, v in contexts.items() if v}


# def get_refresh_status(namespace):
#     """
#     Get a schemas update status through namespace
#     """
#     schema = ESSchemaFile.get(id=namespace, ignore=404, _source="_status")

#     if schema:
#         return RegistryDocument.wraps(schema).meta

#     raise NoEntityError(f"schema '{namespace}' does not exist.")


def store_schema_org_version():
    """
    Store the given schema_org schema version to Schema index metadata
    for future use.
    Make sure you call this function right after you have added the schema_org schema
    (e.g. after add_core is called)
    """
    ver = get_latest_schema_org_version()
    save_schema_index_meta({"schema_org_version": ver})


def get_stored_schema_org_version():
    """
    Get the stored schema_org schema version from Schema index metadata.
    Return None if not found.
    """
    return get_schema_index_meta().get("schema_org_version")
