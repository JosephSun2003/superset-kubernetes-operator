#
# Licensed to the Apache Software Foundation (ASF) under one
# or more contributor license agreements.  See the NOTICE file
# distributed with this work for additional information
# regarding copyright ownership.  The ASF licenses this file
# to you under the Apache License, Version 2.0 (the
# "License"); you may not use this file except in compliance
# with the License.  You may obtain a copy of the License at
#
#   http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing,
# software distributed under the License is distributed on an
# "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
# KIND, either express or implied.  See the License for the
# specific language governing permissions and limitations
# under the License.

"""Standard-library-only Superset asset import runner.

Imports run as a non-destructive PUT-first upsert: an asset that already
exists in Superset is updated through its regular REST API (which never
touches dataset columns/metrics), and only missing assets fall back to the
import endpoint, posted with ``overwrite=false``. Dataset existence resolves
via the by-UUID item GET on 6.1+ and, when that endpoint is absent (6.0
routes it as ``/<int:pk>``), via the list API's uuid filter; the dataset
create path pre-checks the import identity because 6.0's assets import
ignores ``overwrite=false``. Dataset imports require Superset >= 6.0 (5.0
cannot filter by uuid and is unsupported).
"""

import copy
import http.cookiejar
import io
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile

# Password placeholder written into the imported sqlalchemy_uri (matches
# superset.constants.PASSWORD_MASK). Superset stores the real credential
# separately and injects it at connection time.
PASSWORD_MASK = "X" * 10

# On failure the runner writes a small JSON record here; Kubernetes copies
# this file into the pod's termination message, which is how the operator
# learns why the Job failed.
TERMINATION_LOG_PATH = "/dev/termination-log"


class ImportFailure(Exception):
    def __init__(self, category, status="unknown"):
        self.category = category
        self.status = status


def classify_failure(failure):
    """Map a failure onto the coarse category the operator branches on.

    A 4xx response is a client-side configuration problem (bad endpoint, bad
    credentials, invalid payload) that no retry can fix, so it is reported as
    "config_error"; 408 (request timeout) and 429 (throttled) are the
    transient exceptions and stay "http_error". Every other failure keeps its
    own category unchanged -- including an explicit "config_error", which is
    raised directly for invalid encryptedExtraFrom configuration.
    """
    if (failure.category == "http_error"
            and isinstance(failure.status, int)
            and 400 <= failure.status <= 499
            and failure.status not in (408, 429)):
        return "config_error"
    return failure.category


def write_termination_message(payload):
    """Best-effort JSON dump of ``payload`` to the termination log.

    Kubernetes copies this file into the pod's termination message, which is
    how the operator learns why the Job failed; failing to write it is
    non-fatal (the stderr line remains the only trace).
    """
    try:
        with open(TERMINATION_LOG_PATH, "w") as log:
            log.write(json.dumps(payload))
    except OSError:
        pass


def http_request(session, url, data=None, headers=None, method=None):
    """Perform an HTTP request and return ``(status, body)``.

    HTTP-level failures are reported through the returned status code so
    callers can branch on it; only failures below the HTTP layer (DNS,
    refused connections, timeouts) raise ImportFailure("connection_error").
    """
    request = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with session.open(request, timeout=30) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()
    except Exception:
        raise ImportFailure("connection_error") from None


def multipart(fields, bundle):
    boundary = "----superset-" + uuid.uuid4().hex
    body = io.BytesIO()
    for name, value in fields.items():
        body.write(("--" + boundary + "\r\nContent-Disposition: form-data; name=\"" + name + "\"\r\n\r\n" + value + "\r\n").encode())
    body.write(("--" + boundary + "\r\nContent-Disposition: form-data; name=\"bundle\"; filename=\"import.zip\"\r\nContent-Type: application/zip\r\n\r\n").encode())
    body.write(bundle)
    body.write(("\r\n--" + boundary + "--\r\n").encode())
    return boundary, body.getvalue()


def get_json(session, url, headers):
    """GET a JSON API resource; returns ``(status, parsed-body-or-None)``."""
    status, body = http_request(session, url, headers=headers)
    try:
        return status, json.loads(body)
    except ValueError:
        return status, None


def find_database_by_uuid(session, endpoint, headers, database_uuid):
    """Return the numeric id of the database with ``database_uuid``, or None.

    DatabaseRestApi has no uuid item-GET, so the uuid is resolved through the
    list endpoint using the RISON filter the Superset UI itself sends:
    ?q=(filters:!((col:uuid,opr:eq,value:'<uuid>'))). The list response rows
    carry both ``id`` and ``uuid``.
    """
    query = urllib.parse.quote("(filters:!((col:uuid,opr:eq,value:'" + database_uuid + "')))")
    status, payload = get_json(session, endpoint + "/api/v1/database/?q=" + query, headers)
    if status != 200:
        raise ImportFailure("http_error", status)
    rows = (payload or {}).get("result") or []
    if not rows:
        return None
    return rows[0]["id"]


def find_dataset_by_uuid(session, endpoint, headers, dataset_uuid):
    """Return the numeric id of the dataset with ``dataset_uuid``, or None.

    Superset 6.0 routes the dataset item GET as ``/<int:pk>``, so a
    UUID-keyed item GET 404s at the routing layer. The uuid is resolved
    through the list endpoint's uuid filter instead (filterable on 6.0 and
    6.1+). Rows are validated: a server that cannot filter by uuid (5.0)
    answers with unfiltered rows, and a row whose ``uuid`` does not match
    must never be mistaken for the requested dataset.
    """
    query = urllib.parse.quote("(filters:!((col:uuid,opr:eq,value:'" + dataset_uuid + "')))")
    status, payload = get_json(session, endpoint + "/api/v1/dataset/?q=" + query, headers)
    if status != 200:
        raise ImportFailure("http_error", status)
    for row in (payload or {}).get("result") or []:
        if row.get("uuid") == dataset_uuid and row.get("id") is not None:
            return row["id"]
    return None


def find_dataset_by_identity(session, endpoint, headers, asset_uuid, database_id, settings):
    """Return the row of an existing dataset claiming this import identity.

    Superset matches imports on (database, catalog, schema, table_name)
    with keys the import leaves unset dropped from the matcher, so an unset
    catalog or schema matches any value. On 6.0 the assets import hardcodes
    ``overwrite=True`` (the ``overwrite`` form field is not parsed), so
    importing over a foreign dataset with the same identity would rebind its
    uuid and wipe its columns/metrics. This pre-flight detects that case so
    the import can be refused before any mutation.

    The list query narrows by table_name (plus schema/catalog only when the
    spec sets them); the database is matched client-side via the row's
    nested ``database.id`` because the ``database`` filter column supports
    only ``rel_o_m``. Returns the colliding row or None. Best-effort: an
    unresolvable query may be treated by callers as no collision found -- on
    6.1+ the import itself returns a foreign asset unchanged and the
    re-probe then reports identity_collision.
    """
    filters = ["(col:table_name,opr:eq,value:'" + settings["table_name"] + "')"]
    if settings.get("schema"):
        filters.append("(col:schema,opr:eq,value:'" + settings["schema"] + "')")
    if settings.get("catalog"):
        filters.append("(col:catalog,opr:eq,value:'" + settings["catalog"] + "')")
    query = urllib.parse.quote("(filters:!(" + "".join(filters) + "))")
    status, payload = get_json(session, endpoint + "/api/v1/dataset/?q=" + query, headers)
    if status != 200:
        raise ImportFailure("http_error", status)
    for row in (payload or {}).get("result") or []:
        if row.get("uuid") == asset_uuid:
            continue
        if row.get("table_name") != settings["table_name"]:
            continue
        if settings.get("schema") and row.get("schema") != settings["schema"]:
            continue
        if settings.get("catalog") and row.get("catalog") != settings["catalog"]:
            continue
        if (row.get("database") or {}).get("id") != database_id:
            continue
        return row
    return None


def maybe_refresh_dataset(session, endpoint, headers, dataset_id):
    """Refresh the dataset ``dataset_id`` when its GET shows no columns.

    A freshly sparse-imported dataset -- and one restored from soft delete by
    the import, which arms the children sync and wipes columns -- starts
    without TableColumn rows; the refresh repopulates columns and metrics
    from the source database. The probe uses the numeric-id item GET, a
    route every supported Superset version serves. Best effort by design:
    any non-200 refresh outcome is a non-fatal warning and never fails the
    import.
    """
    status, payload = get_json(session, endpoint + "/api/v1/dataset/" + str(dataset_id), headers)
    if status != 200:
        # The dataset id was resolved by a successful probe moments earlier,
        # so a 404 here means the dataset vanished in between -- anomalous,
        # but the refresh stays best-effort and the import still succeeds.
        return
    result = (payload or {}).get("result") or {}
    if result.get("columns") != []:
        return
    refresh_status, _ = http_request(
        session,
        endpoint + "/api/v1/dataset/" + str(dataset_id) + "/refresh",
        headers=headers,
        method="PUT",
    )
    if refresh_status != 200:
        print("dataset refresh warning: HTTP " + str(refresh_status), file=sys.stderr)


def import_bundle(session, endpoint, headers, fields, bundle):
    """POST a zipped asset bundle to the import endpoint; returns the status."""
    boundary, body = multipart(fields, bundle)
    post_headers = dict(headers)
    post_headers["Content-Type"] = "multipart/form-data; boundary=" + boundary
    status, _ = http_request(session, endpoint + "/api/v1/assets/import/", body, post_headers, "POST")
    return status


# encryptedExtraFrom paths are restricted to the JSONPath subset the CRD's
# CEL validation accepts: "$" followed by any number of ".name" or "[...]"
# segments.
ENCRYPTED_EXTRA_PATH_PATTERN = re.compile(r"^\$(?:\.[A-Za-z_][A-Za-z0-9_]*|\[[^\]]+\])*$")
ENCRYPTED_EXTRA_INDEX_PATTERN = re.compile(r"^[0-9]+$")
ENCRYPTED_EXTRA_VERSION_PATTERN = re.compile(r"^(\d+)\.(\d+)")


def encrypted_extra_config_error(message):
    """Fail the import with the terminal config_error category.

    Invalid encryptedExtraFrom configuration (bad JSONPath, missing path
    setting, conflicting paths, non-object root value) can never succeed on
    a retry, so it is reported the same way as a Superset 4xx response: the
    operator records UnableToAccess and stops retrying until the spec
    changes.
    """
    print("encrypted extra configuration error: " + message, file=sys.stderr)
    raise ImportFailure("config_error", 400)


def parse_superset_version(raw):
    """Return (major, minor) from a "6.1.0"-style version string, or None."""
    match = ENCRYPTED_EXTRA_VERSION_PATTERN.match(raw or "")
    if match is None:
        return None
    return int(match.group(1)), int(match.group(2))


def is_pre_61(settings):
    """Report whether the target Superset predates the 6.1 masked import.

    6.0's import bundle accepts only plaintext ``encrypted_extra`` (no
    ``masked_encrypted_extra`` field and no ``encrypted_extra_secrets`` form
    field -- unknown form fields are ignored), while 6.1+ expects the masked
    document plus the secrets form field. A missing or unparseable version
    assumes 6.1+ behavior (the masked path).
    """
    parsed = parse_superset_version(settings.get("superset_version", ""))
    if parsed is None:
        return False
    return parsed < (6, 1)


def parse_encrypted_extra_path(path):
    """Parse an encryptedExtraFrom JSONPath into ordered path segments.

    Returns a list whose items are str dict keys and int list indices; an
    empty list is the document root. Bracket content is a string key when
    quoted, a list index when all digits, and a raw string key otherwise.
    Anything outside the accepted grammar raises config_error.
    """
    if not ENCRYPTED_EXTRA_PATH_PATTERN.fullmatch(path):
        encrypted_extra_config_error("invalid encryptedExtraFrom JSONPath: " + path)
    segments = []
    for match in re.finditer(r"\.([A-Za-z_][A-Za-z0-9_]*)|\[([^\]]*)\]", path):
        name, bracket = match.group(1), match.group(2)
        if name is not None:
            segments.append(name)
        elif len(bracket) > 1 and bracket[0] == bracket[-1] and bracket[0] in ("'", '"'):
            segments.append(bracket[1:-1])
        elif ENCRYPTED_EXTRA_INDEX_PATTERN.fullmatch(bracket):
            segments.append(int(bracket))
        else:
            segments.append(bracket)
    return segments


def coerce_secret_value(value):
    """Coerce a raw secret value into its document form.

    Only JSON objects and arrays count as structured: a value that parses to
    a dict or list is placed whole and untouched; everything else -- a PEM
    key, a password, or a value that parses to a JSON scalar -- stays the
    ORIGINAL raw string. Scalars revert deliberately: str() of the parsed
    value would be lossy ("true" -> "True", 1.50 -> "1.5", quotes dropped).
    Returns ``(coerced, parsed_as_json)`` so callers can decide between
    inline placement and masked injection.
    """
    try:
        parsed = json.loads(value)
    except ValueError:
        return value, False
    if isinstance(parsed, (dict, list)):
        return parsed, True
    return value, False


def set_encrypted_extra_value(document, segments, value, path):
    """Set ``value`` at ``segments`` inside ``document``, in place.

    Intermediate containers are created as needed: dicts for str segments,
    lists for int segments (shaped by the following segment). Walking into a
    non-container, walking through a scalar, a leaf that already holds a
    value, and an out-of-range list index are all config errors -- the paths
    this CR declares must be disjoint and must not collide.
    """
    node = document
    for position, segment in enumerate(segments):
        leaf = position == len(segments) - 1
        next_segment = None if leaf else segments[position + 1]
        if isinstance(segment, int):
            if not isinstance(node, list):
                encrypted_extra_config_error(
                    "encryptedExtraFrom path " + path + " walks into a value that is not a list"
                )
            if segment > len(node):
                encrypted_extra_config_error(
                    "encryptedExtraFrom path " + path + " index out of range"
                )
            if segment == len(node):
                if leaf:
                    node.append(value)
                else:
                    child = {} if isinstance(next_segment, str) else []
                    node.append(child)
                    node = child
            elif leaf:
                encrypted_extra_config_error(
                    "encryptedExtraFrom path " + path + " already has a value"
                )
            else:
                child = node[segment]
                if not isinstance(child, (dict, list)):
                    encrypted_extra_config_error(
                        "encryptedExtraFrom path " + path + " conflicts with an existing value"
                    )
                node = child
        else:
            if not isinstance(node, dict):
                encrypted_extra_config_error(
                    "encryptedExtraFrom path " + path + " walks into a value that is not an object"
                )
            if leaf:
                if segment in node:
                    encrypted_extra_config_error(
                        "encryptedExtraFrom path " + path + " already has a value"
                    )
                node[segment] = value
            elif segment not in node:
                child = {} if isinstance(next_segment, str) else []
                node[segment] = child
                node = child
            else:
                child = node[segment]
                if isinstance(child, dict) or (isinstance(child, list) and isinstance(next_segment, int)):
                    node = child
                else:
                    encrypted_extra_config_error(
                        "encryptedExtraFrom path " + path + " conflicts with an existing value"
                    )


def merge_encrypted_extra_root(target, incoming, path):
    """Deep-merge a root-path JSON object into the document being built.

    Missing keys are taken from ``incoming``, dict-dict collisions recurse,
    and any other collision (scalar overwrite, list mismatch) is a config
    error.
    """
    for key, incoming_value in incoming.items():
        if key not in target:
            target[key] = incoming_value
        elif isinstance(target[key], dict) and isinstance(incoming_value, dict):
            merge_encrypted_extra_root(target[key], incoming_value, path)
        else:
            encrypted_extra_config_error(
                "encryptedExtraFrom path " + path
                + " conflicts with an existing value at '" + str(key) + "'"
            )


def update_dataset(session, endpoint, headers, settings, asset_uuid, database_id, payload):
    """PUT the submitted fields onto an existing dataset, then refresh if bare.

    Update path: PUT only rewrites the submitted fields (plain setattr
    loop), so existing columns/metrics -- and the charts bound to them --
    are left untouched. UpdateDatasetCommand honors database_id: it pops
    the key, resolves the Database model, and setattr()s it back onto
    the dataset (superset/commands/dataset/update.py), so sending it
    also performs a rebind when the target database differs.
    """
    dataset_id = (payload or {}).get("id")
    result = (payload or {}).get("result") or {}
    if dataset_id is None:
        raise ValueError("dataset response is missing an id")
    body = {"table_name": settings["table_name"], "database_id": database_id}
    for key in ("sql", "schema", "catalog", "extra"):
        if key in settings:
            body[key] = settings[key]
    # always_filter_main_dttm has load_default=False in DatasetPutSchema:
    # omitting it would force False onto the dataset, so echo the stored
    # value back whenever the GET response exposes it.
    if "always_filter_main_dttm" in result:
        body["always_filter_main_dttm"] = result["always_filter_main_dttm"]
    put_headers = dict(headers)
    put_headers["Content-Type"] = "application/json"
    put_status, _ = http_request(
        session,
        endpoint + "/api/v1/dataset/" + str(dataset_id),
        json.dumps(body).encode(),
        put_headers,
        "PUT",
    )
    if put_status != 200:
        raise ImportFailure("http_error", put_status)
    # A dataset left with zero columns (e.g. wrecked by a destructive
    # import) is healed by the refresh; populated datasets skip it.
    maybe_refresh_dataset(session, endpoint, headers, dataset_id)
    print("dataset updated: " + asset_uuid)


def run_dataset(session, endpoint, headers, settings, asset_uuid, fields, bundle):
    # The dataset always targets a database that must already exist: the
    # sparse import bundle resolves database_uuid against it, and the PUT
    # body pins it via database_id.
    database_id = find_database_by_uuid(session, endpoint, headers, settings["database_uuid"])
    if database_id is None:
        print("target database not found: " + settings["database_uuid"], file=sys.stderr)
        raise ValueError("target database not found: " + settings["database_uuid"])

    status, payload = get_json(session, endpoint + "/api/v1/dataset/" + asset_uuid, headers)
    if status == 200:
        # 6.1+ also serves the dataset item GET keyed by uuid.
        update_dataset(session, endpoint, headers, settings, asset_uuid, database_id, payload)
        return
    if status != 404:
        raise ImportFailure("http_error", status)

    # 6.0 routes the dataset item GET as /<int:pk>, so the UUID-keyed probe
    # above 404s at the routing layer even when the dataset exists.
    # Disambiguate through the list endpoint's uuid filter. A failing lookup
    # is a warning, not fatal: the import POST below is authoritative and
    # surfaces the real API error (this also keeps a 5.0 server, which
    # cannot filter datasets by uuid at all, failing through its import
    # path rather than at the lookup).
    try:
        dataset_id = find_dataset_by_uuid(session, endpoint, headers, asset_uuid)
    except ImportFailure as failure:
        print("dataset uuid lookup failed: HTTP " + str(failure.status), file=sys.stderr)
        dataset_id = None
    if dataset_id is not None:
        status, payload = get_json(session, endpoint + "/api/v1/dataset/" + str(dataset_id), headers)
        if status == 200:
            update_dataset(session, endpoint, headers, settings, asset_uuid, database_id, payload)
            return
        if status != 404:
            raise ImportFailure("http_error", status)
        # Deleted between the two calls: fall through to the create path.

    # Create path. The pre-flight below runs on every create (no version
    # read): on 6.0 the assets import hardcodes overwrite=True and ignores
    # the overwrite form field, so importing over a foreign dataset with
    # the same identity (same database, catalog, schema and table_name)
    # would rebind its uuid and wipe its columns/metrics -- the pre-flight
    # refuses without importing. On 6.1+ it merely shortens the path to the
    # same IdentityCollision outcome. The import endpoint answers with an
    # unconditional {"message": "OK"}, so the re-probe below still
    # distinguishes a real creation from a silent no-op the pre-flight
    # could not see.
    collision = None
    try:
        collision = find_dataset_by_identity(session, endpoint, headers, asset_uuid, database_id, settings)
    except ImportFailure as failure:
        # Best-effort guard: an unresolvable identity query is a warning,
        # not a refusal -- on 6.1+ the import itself then returns a foreign
        # asset unchanged and the re-probe below reports identity_collision.
        print("dataset identity pre-flight failed: HTTP " + str(failure.status), file=sys.stderr)
    if collision is not None:
        raise ImportFailure("identity_collision", 404)
    post_status = import_bundle(session, endpoint, headers, fields, bundle)
    if post_status != 200:
        raise ImportFailure("http_error", post_status)
    # Collision check: find_dataset_by_uuid must now resolve OUR uuid -- a
    # miss after a 200 proves the import no-opped onto a foreign dataset
    # with the same identity. Unlike the pre-import lookup, a failure here
    # is NOT swallowed: a transient list failure after a successful import
    # must surface as http_error and be retried, not be misreported as a
    # collision.
    dataset_id = find_dataset_by_uuid(session, endpoint, headers, asset_uuid)
    if dataset_id is None:
        raise ImportFailure("identity_collision", 404)
    # A fresh sparse import creates the dataset with zero columns and the
    # refresh repopulates them.
    maybe_refresh_dataset(session, endpoint, headers, dataset_id)
    print("dataset imported: " + asset_uuid)


def run_database(session, endpoint, headers, settings, asset_uuid, fields, bundle, real_uri, encrypted_extra_doc):
    database_id = find_database_by_uuid(session, endpoint, headers, asset_uuid)
    if database_id is not None:
        # Update path: PUT the fields this CR manages with their real values.
        # Omitted keys preserve what the UI (or a previous import) stored --
        # most importantly ``extra``, whose UI-edited content is preserved by
        # not sending it at all.
        uri = real_uri
        if not uri:
            engine = settings.get("engine", "")
            host = os.environ.get("DB_HOST", settings.get("host", ""))
            port = os.environ.get("DB_PORT", settings.get("port", ""))
            database = os.environ.get("DB_NAME", settings.get("database", ""))
            user = os.environ.get("DB_USERNAME", settings.get("username", ""))
            real_password = os.environ.get("DB_PASSWORD", "")
            authority = urllib.parse.quote(user, safe="")
            if real_password:
                # The password must ride in the URI (percent-encoded) so
                # set_sqlalchemy_uri stores it; a URI without a password
                # component would silently wipe the stored credential.
                authority += ":" + urllib.parse.quote(real_password, safe="")
            if authority:
                authority += "@"
            authority += host + ((":" + port) if port else "")
            uri = engine + "://" + authority + (("/" + urllib.parse.quote(database, safe="")) if database else "")
        body = {"database_name": settings["name"], "sqlalchemy_uri": uri}
        for key in ("allow_dml", "allow_file_upload", "expose_in_sqllab", "impersonate_user"):
            if key in settings:
                body[key] = settings[key] == "true"
        if encrypted_extra_doc:
            # The nested document carries the real values for the paths this
            # CR manages; Superset REPLACES the stored encrypted_extra with
            # it, so fields not covered by encryptedExtraFrom are not
            # preserved (this is the operator-managed partial document).
            # Omitted entirely when there are none.
            body["masked_encrypted_extra"] = json.dumps(encrypted_extra_doc)
        ssh_tunnel = os.environ.get("SSH_TUNNEL")
        if ssh_tunnel:
            tunnel = json.loads(ssh_tunnel)
            for env, key in (("SSH_TUNNEL_PASSWORD", "password"),
                             ("SSH_TUNNEL_PRIVATE_KEY", "private_key"),
                             ("SSH_TUNNEL_PRIVATE_KEY_PASSWORD", "private_key_password")):
                value = os.environ.get(env)
                if value:
                    tunnel[key] = value
            body["ssh_tunnel"] = tunnel
        put_headers = dict(headers)
        put_headers["Content-Type"] = "application/json"
        put_status, _ = http_request(
            session,
            endpoint + "/api/v1/database/" + str(database_id),
            json.dumps(body).encode(),
            put_headers,
            "PUT",
        )
        if put_status != 200:
            raise ImportFailure("http_error", put_status)
        print("database updated: " + asset_uuid)
        return

    # Create path: the bundle's UUID was just verified to be absent, so
    # overwrite=false cannot clobber an existing database.
    post_status = import_bundle(session, endpoint, headers, fields, bundle)
    if post_status != 200:
        raise ImportFailure("http_error", post_status)
    # Collision check: the import endpoints answer with an unconditional
    # {"message": "OK"}, and Superset's importer matches an existing database
    # by database_name (verified in
    # superset/commands/database/importers/v1/utils.py and
    # Database.import_from_dict), silently UPDATING that foreign database in
    # place with a fresh UUID instead of creating ours. An empty re-resolve
    # therefore proves a same-name database claimed the import; there is no
    # observed 404 to report, so the status stays "unknown".
    database_id = find_database_by_uuid(session, endpoint, headers, asset_uuid)
    if database_id is None:
        raise ImportFailure("identity_collision")
    print("database imported: " + asset_uuid)


def run():
    settings = json.loads(os.environ["SUPERSET_IMPORT_SETTINGS"])
    username = os.environ["SUPERSET_USERNAME"]
    password = os.environ["SUPERSET_PASSWORD"]
    endpoint = settings.pop("endpoint").rstrip("/")
    kind = settings.pop("kind")
    asset_uuid = settings["uuid"]
    settings.pop("uuid")
    asset = {"version": "1.0.0", "uuid": asset_uuid}
    passwords = {}
    ssh_passwords, ssh_keys, ssh_key_passwords, encrypted_extra_secrets = {}, {}, {}, {}
    real_uri = ""

    if kind == "database":
        asset_path = "databases/" + asset_uuid + ".yaml"
        uri = os.environ.get("DATABASE_URI", "")
        if uri:
            real_uri = uri  # sent verbatim on the PUT update path
            parsed = urllib.parse.urlsplit(uri)
            real_password = urllib.parse.unquote(parsed.password or "")
            host = parsed.hostname or ""
            if parsed.port:
                host += ":" + str(parsed.port)
            safe_netloc = host
            if parsed.username:
                credentials = urllib.parse.quote(urllib.parse.unquote(parsed.username), safe="")
                if real_password:
                    credentials += ":" + PASSWORD_MASK  # The actual credential is sent separately.
                safe_netloc = credentials + "@" + host
            safe_uri = urllib.parse.urlunsplit((parsed.scheme, safe_netloc, parsed.path, parsed.query, parsed.fragment))
        else:
            engine = settings.get("engine", "")
            host = os.environ.get("DB_HOST", settings.get("host", ""))
            port = os.environ.get("DB_PORT", settings.get("port", ""))
            database = os.environ.get("DB_NAME", settings.get("database", ""))
            user = os.environ.get("DB_USERNAME", settings.get("username", ""))
            real_password = os.environ.get("DB_PASSWORD", "")
            authority = urllib.parse.quote(user, safe="")
            if real_password:
                authority += ":" + PASSWORD_MASK  # The actual credential is sent separately.
            if authority:
                authority += "@"
            authority += host + ((":" + port) if port else "")
            safe_uri = engine + "://" + authority + (("/" + urllib.parse.quote(database, safe="")) if database else "")
        asset.update({"database_name": settings["name"], "sqlalchemy_uri": safe_uri})
        # Superset's import_database() reads config["extra"] unconditionally.
        asset["extra"] = {}
        ssh_tunnel = os.environ.get("SSH_TUNNEL")
        if ssh_tunnel:
            asset["ssh_tunnel"] = json.loads(ssh_tunnel)
        for key in ("allow_dml", "allow_file_upload", "expose_in_sqllab", "impersonate_user"):
            if key in settings:
                asset[key] = settings[key] == "true"
        if real_password:
            passwords[asset_path] = real_password
        for env, target in (("SSH_TUNNEL_PASSWORD", ssh_passwords),
                            ("SSH_TUNNEL_PRIVATE_KEY", ssh_keys),
                            ("SSH_TUNNEL_PRIVATE_KEY_PASSWORD", ssh_key_passwords)):
            value = os.environ.get(env)
            if value:
                target[asset_path] = value
        # encryptedExtraFrom entries arrive as ENCRYPTED_EXTRA_<n> env vars
        # paired with encrypted_extra_path_<n> settings. They are merged into
        # ONE nested document, processed in index order so the build is
        # deterministic regardless of environment iteration order. Values
        # that parse as JSON objects or arrays are placed whole; everything
        # else keeps its original raw string.
        entries = []
        for key, value in os.environ.items():
            if key.startswith("ENCRYPTED_EXTRA_") and key.rsplit("_", 1)[-1].isdigit():
                entries.append((int(key.rsplit("_", 1)[-1]), value))
        pre_61 = is_pre_61(settings)
        encrypted_extra_doc, masked_doc = {}, {}
        seen_paths = set()
        for index, value in sorted(entries, key=lambda entry: entry[0]):
            setting = "encrypted_extra_path_" + str(index)
            path = settings.get(setting)
            if path is None:
                encrypted_extra_config_error(
                    setting + " setting is missing for ENCRYPTED_EXTRA_" + str(index)
                )
            segments = parse_encrypted_extra_path(path)
            if tuple(segments) in seen_paths:
                encrypted_extra_config_error("duplicate encryptedExtraFrom path: " + path)
            seen_paths.add(tuple(segments))
            coerced, parsed = coerce_secret_value(value)
            if not segments:
                # The root path seeds the document base: the value must be a
                # JSON object, deep-merged into both documents (a parsed
                # object rides inline, so the masked document carries it
                # unmasked too).
                if not isinstance(coerced, dict):
                    encrypted_extra_config_error(
                        "root encryptedExtraFrom path '" + path + "' requires a JSON object value"
                    )
                merge_encrypted_extra_root(encrypted_extra_doc, coerced, path)
                # A deep copy: the parsed object must not be shared by both
                # documents, or a later entry mutating one subtree would leak
                # into the other.
                merge_encrypted_extra_root(masked_doc, copy.deepcopy(coerced), path)
                continue
            set_encrypted_extra_value(encrypted_extra_doc, segments, coerced, path)
            set_encrypted_extra_value(
                masked_doc, segments, coerced if parsed else PASSWORD_MASK, path
            )
            if not parsed and not pre_61:
                # Unparseable values are masked in the 6.1+ bundle and
                # injected server-side by Superset at the now-existing leaf.
                encrypted_extra_secrets[path] = value
        if encrypted_extra_doc:
            if pre_61:
                # 6.0's import schema accepts only plaintext encrypted_extra:
                # real values go inline and the secrets form field stays
                # empty (6.0 ignores unknown form fields anyway).
                asset["encrypted_extra"] = json.dumps(encrypted_extra_doc)
            else:
                asset["masked_encrypted_extra"] = json.dumps(masked_doc)
    elif kind == "dataset":
        asset_path = "datasets/" + asset_uuid + ".yaml"
        asset.update({"table_name": settings["table_name"], "database_uuid": settings["database_uuid"]})
        for key in ("sql", "schema", "catalog", "extra"):
            if key in settings:
                asset[key] = settings[key]
    else:
        raise ImportFailure("invalid_asset_kind")

    bundle_io = io.BytesIO()
    with zipfile.ZipFile(bundle_io, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("import/metadata.yaml", json.dumps({"version": "1.0.0", "type": "assets"}))
        archive.writestr("import/" + asset_path, json.dumps(asset))

    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    login = json.dumps({"username": username, "password": password, "provider": "db", "refresh": True}).encode()
    login_status, body = http_request(opener, endpoint + "/api/v1/security/login", login, {"Content-Type": "application/json"})
    if login_status != 200:
        raise ImportFailure("http_error", login_status)
    token = json.loads(body)["access_token"]
    headers = {"Authorization": "Bearer " + token}
    csrf_status, body = http_request(opener, endpoint + "/api/v1/security/csrf_token/", headers=headers)
    if csrf_status != 200:
        raise ImportFailure("http_error", csrf_status)
    csrf = json.loads(body)["result"]
    headers.update({"X-CSRFToken": csrf, "Referer": endpoint + "/"})
    fields = {
        "overwrite": "false",
        "passwords": json.dumps(passwords),
        "ssh_tunnel_passwords": json.dumps(ssh_passwords),
        "ssh_tunnel_private_keys": json.dumps(ssh_keys),
        "ssh_tunnel_private_key_passwords": json.dumps(ssh_key_passwords),
        "encrypted_extra_secrets": json.dumps({asset_path: encrypted_extra_secrets}),
    }
    if kind == "dataset":
        # Sparse mode resolves database_uuid against databases that already
        # exist in Superset instead of only those in this bundle.
        fields["sparse"] = "true"
        run_dataset(opener, endpoint, headers, settings, asset_uuid, fields, bundle_io.getvalue())
    else:
        run_database(opener, endpoint, headers, settings, asset_uuid, fields,
                     bundle_io.getvalue(), real_uri, encrypted_extra_doc)


if __name__ == "__main__":
    try:
        run()
    except ImportFailure as failure:
        # The exit code stays a plain 1 for every failure; the termination
        # message below is the structured channel the operator reads.
        category = classify_failure(failure)
        write_termination_message({"category": category, "status": failure.status})
        print("import failed: HTTP " + str(failure.status) + " (" + category + ")", file=sys.stderr)
        sys.exit(1)
    except Exception:
        write_termination_message({"category": "configuration_or_protocol_error", "status": "unknown"})
        print("import failed: HTTP unknown (configuration_or_protocol_error)", file=sys.stderr)
        sys.exit(1)
