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

"""In-process unit tests for the stdlib-only Superset asset import runner.

A stub HTTP server implements the slice of the Superset REST API the runner
touches (login, CSRF, database lookup, dataset list lookup, dataset
probe/update/refresh, asset import) with fixture-driven responses. Every
request is recorded with its JSON or multipart body parsed, so tests assert
on exact payloads: the PUT-first update bodies, the sparse import bundles,
credential masking, and the best-effort dataset refresh. The failure
classifier and the termination-message writer are exercised directly.
"""

import contextlib
import io
import json
import os
import re
import sys
import tempfile
import threading
import traceback
import unittest
import urllib.parse
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import superset_import_runner

DATABASE_UUID = "3f2b6c1a-9d4e-4f67-a1b2-c3d4e5f60718"
DATASET_UUID = "7a1c9e2b-4d5f-4a3b-9c8d-0e1f2a3b4c5d"
DATABASE_ID = 7
DATASET_ID = 42
TOKEN = "test-token"
CSRF = "csrf-token"
ZIP_LOCAL_FILE_HEADER = b"PK\x03\x04"


def read_zip(data):
    """Return {archive-entry-name: text-content} for a zip built by the runner."""
    entries = {}
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        for name in archive.namelist():
            entries[name] = archive.read(name).decode("utf-8")
    return entries


def parse_multipart(body, content_type):
    """Split a multipart body built by ``superset_import_runner.multipart()``.

    The runner emits flat ``--<boundary>``-separated parts whose value is
    everything between the ``\\r\\n\\r\\n`` header terminator and the ``\\r\\n``
    preceding the next delimiter. Returns ``(fields, bundle)`` where ``fields``
    maps form names to text values and ``bundle`` is the raw zip bytes.
    """
    boundary = content_type.split("boundary=", 1)[1].strip()
    delimiter = ("--" + boundary).encode()
    fields, bundle = {}, None
    for raw in body.split(delimiter)[1:]:
        if raw.startswith(b"--"):  # the "--\r\n" remainder of the closing marker
            continue
        raw = raw.lstrip(b"\r\n")
        if raw.endswith(b"\r\n"):
            raw = raw[:-2]
        headers_blob, separator, value = raw.partition(b"\r\n\r\n")
        if not separator:
            continue
        headers = headers_blob.decode("latin-1")
        name = re.search(r'name="([^"]*)"', headers)
        if name is None:
            continue
        if 'filename="' in headers:
            bundle = value
        else:
            fields[name.group(1)] = value.decode("utf-8")
    return fields, bundle


class StubSupersetHandler(BaseHTTPRequestHandler):
    """Serves fixture-driven responses and records every request it handles."""

    def log_message(self, fmt, *args):
        pass  # keep test output clean

    def do_GET(self):
        self._handle()

    def do_POST(self):
        self._handle()

    def do_PUT(self):
        self._handle()

    def _handle(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        path = urllib.parse.urlsplit(self.path)
        entry = {
            "method": self.command,
            "path": path.path,
            "query": path.query,
            # Lowercased: urllib re-cases header names on the wire, so lookups
            # must not depend on the exact spelling.
            "headers": {name.lower(): value for name, value in self.headers.items()},
            "body": body,
        }
        try:
            self._parse_body(entry)
            state = self.server.state
            with state["lock"]:
                state["requests"].append(entry)
            self._route(path.path, entry, state["fixture"])
        except Exception as exc:  # surface stub bugs as clearly failed tests
            traceback.print_exc()
            try:
                self._respond(500, {"stub_handler_error": repr(exc)})
            except Exception:
                pass

    def _parse_body(self, entry):
        content_type = self.headers.get("Content-Type", "")
        if content_type.startswith("multipart/form-data"):
            entry["fields"], bundle = parse_multipart(entry["body"], content_type)
            if bundle is not None:
                # Plain raise, not assertEqual: this handler is not a TestCase,
                # and the failure must surface as a 500 the runner reports.
                if bundle[:4] != ZIP_LOCAL_FILE_HEADER:
                    raise ValueError(
                        "multipart parsing mangled the bundle bytes: %r" % bundle[:16]
                    )
                entry["bundle"] = read_zip(bundle)
        elif "application/json" in content_type and entry["body"]:
            try:
                entry["json"] = json.loads(entry["body"])
            except ValueError:
                entry["json"] = None

    def _route(self, path, entry, fixture):
        if self.command == "POST" and path == "/api/v1/security/login":
            self._respond(200, {"access_token": TOKEN})
        elif self.command == "GET" and path == "/api/v1/security/csrf_token/":
            self._respond(200, {"result": CSRF})
        elif self.command == "GET" and path == "/api/v1/database/":
            # List responses are either a static body or consumed in order
            # with the last one repeating (same convention as dataset_probes);
            # sequences let the pre-import lookup and the post-import
            # re-resolve observe different states.
            listing = fixture["database_list"]
            if isinstance(listing, list):
                listing = listing.pop(0) if len(listing) > 1 else listing[0]
            self._respond(200, listing)
        elif self.command == "GET" and path == "/api/v1/dataset/":
            # List responses (uuid resolution, identity pre-flight, and the
            # post-import re-probe) are consumed in order; the last one
            # repeats (same convention as dataset_probes and database_list).
            listings = fixture["dataset_list"]
            listing = listings.pop(0) if len(listings) > 1 else listings[0]
            self._respond(listing["status"], listing.get("body", {}))
        elif self.command == "GET" and path.startswith("/api/v1/dataset/"):
            # Probe responses are consumed in order; the last one repeats.
            probes = fixture["dataset_probes"]
            probe = probes.pop(0) if len(probes) > 1 else probes[0]
            self._respond(probe["status"], probe.get("body", {}))
        elif self.command == "PUT" and path.startswith("/api/v1/dataset/") and path.endswith("/refresh"):
            status = fixture["refresh_status"]
            self._respond(status, {"message": "refreshed"} if status == 200 else {"message": "boom"})
        elif self.command == "PUT" and path.startswith("/api/v1/dataset/"):
            status = fixture["dataset_put_status"]
            self._respond(status, {"message": "ok"} if status == 200 else {"message": "rejected"})
        elif self.command == "PUT" and path.startswith("/api/v1/database/"):
            status = fixture["database_put_status"]
            self._respond(status, {"message": "ok"} if status == 200 else {"message": "rejected"})
        elif self.command == "POST" and path == "/api/v1/assets/import/":
            self._respond(fixture["import_status"], {"message": "imported"})
        else:
            self._respond(500, {"unexpected": entry["method"] + " " + path})

    def _respond(self, status, payload):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class SupersetImportRunnerTest(unittest.TestCase):
    """Drives superset_import_runner.run() against a fixture-driven stub API."""

    maxDiff = None

    def setUp(self):
        self.requests = []
        self._lock = threading.Lock()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), StubSupersetHandler)
        self.server.state = {"requests": self.requests, "fixture": None, "lock": self._lock}
        self.endpoint = "http://127.0.0.1:%d" % self.server.server_address[1]
        # A short poll interval keeps tearDown's shutdown() from stalling ~0.5s
        # per test (serve_forever's default is 0.5s).
        self._thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        self._thread.start()
        self.set_fixture()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(timeout=5)

    def set_fixture(self, **overrides):
        """Install per-test stub responses; defaults describe a successful dataset update."""
        fixture = {
            "database_list": {"count": 1, "result": [{"id": DATABASE_ID, "uuid": DATABASE_UUID}]},
            "dataset_list": [{"status": 200, "body": {"count": 0, "result": []}}],
            "dataset_probes": [
                {"status": 200, "body": {"id": DATASET_ID, "result": {"columns": [{"column_name": "id"}]}}}
            ],
            "dataset_put_status": 200,
            "refresh_status": 200,
            "import_status": 200,
            "database_put_status": 200,
        }
        fixture.update(overrides)
        self.server.state["fixture"] = fixture
        return fixture

    def run_runner(self, settings, env=None):
        """Run the runner in-process with a scrubbed environment; returns (stdout, stderr)."""
        payload = dict(settings)
        payload["endpoint"] = self.endpoint
        environ = {"SUPERSET_USERNAME": "admin", "SUPERSET_PASSWORD": "superset-password"}
        environ.update(env or {})
        environ["SUPERSET_IMPORT_SETTINGS"] = json.dumps(payload)
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, environ, clear=True):
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                superset_import_runner.run()
        return stdout.getvalue(), stderr.getvalue()

    def run_runner_failure(self, settings, env=None):
        with self.assertRaises(superset_import_runner.ImportFailure) as raised:
            self.run_runner(settings, env)
        return raised.exception

    def all_requests(self, method, path):
        return [entry for entry in self.requests if entry["method"] == method and entry["path"] == path]

    def single(self, method, path):
        matches = self.all_requests(method, path)
        self.assertEqual(len(matches), 1, "expected exactly one %s %s, got %d" % (method, path, len(matches)))
        return matches[0]

    def import_posts(self):
        return self.all_requests("POST", "/api/v1/assets/import/")

    def only_multipart(self):
        matches = [
            entry
            for entry in self.requests
            if entry["headers"].get("content-type", "").startswith("multipart/form-data")
        ]
        self.assertEqual(len(matches), 1, "expected exactly one import POST, got %d" % len(matches))
        return matches[0]

    def assert_authorized(self, entry):
        self.assertEqual(entry["headers"].get("authorization"), "Bearer " + TOKEN)
        self.assertEqual(entry["headers"].get("x-csrftoken"), CSRF)
        self.assertEqual(entry["headers"].get("referer"), self.endpoint + "/")

    def test_dataset_create_posts_sparse_bundle_and_refreshes(self):
        self.set_fixture(
            dataset_probes=[
                {"status": 404, "body": {"message": "Dataset not found"}},
                {"status": 200, "body": {"id": DATASET_ID, "result": {"columns": []}}},
            ],
            dataset_list=[
                # uuid disambiguation, identity pre-flight, post-import re-probe.
                {"status": 200, "body": {"count": 0, "result": []}},
                {"status": 200, "body": {"count": 0, "result": []}},
                {"status": 200, "body": {"count": 1, "result": [{"id": DATASET_ID, "uuid": DATASET_UUID}]}},
            ],
        )
        settings = {
            "kind": "dataset",
            "uuid": DATASET_UUID,
            "database_uuid": DATABASE_UUID,
            "table_name": "events",
            "sql": "SELECT id FROM events",
            "extra": {"certification": {"details": "verified"}},
        }
        out, _ = self.run_runner(settings)

        login = self.single("POST", "/api/v1/security/login")
        self.assertEqual(
            login["json"],
            {"username": "admin", "password": "superset-password", "provider": "db", "refresh": True},
        )
        self.assertIsNone(login["headers"].get("authorization"))
        csrf = self.single("GET", "/api/v1/security/csrf_token/")
        self.assertEqual(csrf["headers"].get("authorization"), "Bearer " + TOKEN)
        self.assertIsNone(csrf["headers"].get("x-csrftoken"))

        lookup = self.single("GET", "/api/v1/database/")
        self.assertIn("value:'%s'" % DATABASE_UUID, urllib.parse.unquote(lookup["query"]))

        # 6.0-style resolution: the UUID-keyed item GET 404s (6.0 routes the
        # item as /<int:pk>), so existence falls to the list endpoint -- a
        # uuid-filtered disambiguation before the import, the
        # table_name-filtered identity pre-flight, and a uuid-filtered
        # re-probe after it. The resolved dataset is then probed on the
        # int-route item GET (served by every version) for the refresh.
        self.assertEqual(len(self.all_requests("GET", "/api/v1/dataset/" + DATASET_UUID)), 1)
        self.assertEqual(len(self.all_requests("GET", "/api/v1/dataset/%d" % DATASET_ID)), 1)
        lists = self.all_requests("GET", "/api/v1/dataset/")
        self.assertEqual(len(lists), 3)
        uuid_filter = "(filters:!((col:uuid,opr:eq,value:'%s')))" % DATASET_UUID
        self.assertTrue(lists[0]["query"].startswith("q="), lists[0]["query"])
        self.assertEqual(urllib.parse.unquote(lists[0]["query"][2:]), uuid_filter)
        self.assertEqual(
            urllib.parse.unquote(lists[1]["query"][2:]),
            "(filters:!((col:table_name,opr:eq,value:'events')))",
        )
        self.assertTrue(lists[2]["query"].startswith("q="), lists[2]["query"])
        self.assertEqual(urllib.parse.unquote(lists[2]["query"][2:]), uuid_filter)

        imported = self.only_multipart()
        self.assert_authorized(imported)
        fields = imported["fields"]
        self.assertEqual(fields["overwrite"], "false")
        self.assertEqual(fields["sparse"], "true")
        self.assertEqual(fields["passwords"], "{}")
        self.assertEqual(fields["ssh_tunnel_passwords"], "{}")
        self.assertEqual(fields["ssh_tunnel_private_keys"], "{}")
        self.assertEqual(fields["ssh_tunnel_private_key_passwords"], "{}")
        self.assertEqual(
            json.loads(fields["encrypted_extra_secrets"]),
            {"datasets/%s.yaml" % DATASET_UUID: {}},
        )

        bundle = imported["bundle"]
        self.assertEqual(
            sorted(bundle),
            ["import/datasets/%s.yaml" % DATASET_UUID, "import/metadata.yaml"],
        )
        self.assertEqual(bundle["import/metadata.yaml"], json.dumps({"version": "1.0.0", "type": "assets"}))
        self.assertEqual(
            json.loads(bundle["import/datasets/%s.yaml" % DATASET_UUID]),
            {
                "version": "1.0.0",
                "uuid": DATASET_UUID,
                "table_name": "events",
                "database_uuid": DATABASE_UUID,
                "sql": "SELECT id FROM events",
                "extra": {"certification": {"details": "verified"}},
            },
        )

        # The fresh dataset reported zero columns, so the refresh ran.
        self.single("PUT", "/api/v1/dataset/%d/refresh" % DATASET_ID)
        self.assertIn("dataset imported: " + DATASET_UUID, out)

    def test_dataset_update_puts_submitted_fields_and_echoes_main_dttm(self):
        self.set_fixture(
            dataset_probes=[
                {
                    "status": 200,
                    "body": {
                        "id": DATASET_ID,
                        "result": {"columns": [{"column_name": "id"}], "always_filter_main_dttm": True},
                    },
                }
            ],
        )
        settings = {
            "kind": "dataset",
            "uuid": DATASET_UUID,
            "database_uuid": DATABASE_UUID,
            "table_name": "events",
            "sql": "SELECT id FROM events",
            "schema": "public",
        }
        out, _ = self.run_runner(settings)

        put = self.single("PUT", "/api/v1/dataset/%d" % DATASET_ID)
        self.assert_authorized(put)
        self.assertEqual(put["headers"].get("content-type"), "application/json")
        self.assertEqual(
            put["json"],
            {
                "table_name": "events",
                "database_id": DATABASE_ID,
                "sql": "SELECT id FROM events",
                "schema": "public",
                "always_filter_main_dttm": True,
            },
        )
        # The PUT must never rewrite identity or stored children: sending them
        # would either fail validation or clobber UI-managed state.
        for absent in ("uuid", "columns", "metrics", "editors"):
            with self.subTest(absent=absent):
                self.assertNotIn(absent, put["json"])
        self.assertEqual(self.all_requests("PUT", "/api/v1/dataset/%d/refresh" % DATASET_ID), [])
        self.assertIn("dataset updated: " + DATASET_UUID, out)

    def test_dataset_refresh_failure_is_non_fatal(self):
        self.set_fixture(
            dataset_probes=[{"status": 200, "body": {"id": DATASET_ID, "result": {"columns": []}}}],
            refresh_status=500,
        )
        settings = {
            "kind": "dataset",
            "uuid": DATASET_UUID,
            "database_uuid": DATABASE_UUID,
            "table_name": "events",
        }
        out, err = self.run_runner(settings)  # must not raise

        refresh = self.single("PUT", "/api/v1/dataset/%d/refresh" % DATASET_ID)
        self.assert_authorized(refresh)
        self.assertIn("dataset refresh warning: HTTP 500", err)
        self.assertIn("dataset updated: " + DATASET_UUID, out)

    def test_dataset_put_rejection_raises_http_error(self):
        self.set_fixture(dataset_put_status=422)
        settings = {
            "kind": "dataset",
            "uuid": DATASET_UUID,
            "database_uuid": DATABASE_UUID,
            "table_name": "events",
        }
        failure = self.run_runner_failure(settings)

        self.assertEqual(failure.category, "http_error")
        self.assertEqual(failure.status, 422)
        self.assertEqual(self.import_posts(), [])
        self.assertEqual(self.all_requests("PUT", "/api/v1/dataset/%d/refresh" % DATASET_ID), [])

    def test_dataset_create_re_probe_failure_raises_http_error(self):
        self.set_fixture(
            dataset_probes=[{"status": 404, "body": {"message": "Dataset not found"}}],
            dataset_list=[
                {"status": 200, "body": {"count": 0, "result": []}},
                {"status": 200, "body": {"count": 0, "result": []}},
                {"status": 500, "body": {"message": "boom"}},
            ],
        )
        settings = {
            "kind": "dataset",
            "uuid": DATASET_UUID,
            "database_uuid": DATABASE_UUID,
            "table_name": "events",
        }
        failure = self.run_runner_failure(settings)

        # The import answered 200, but the post-import re-probe (now a list
        # lookup) failed transiently: that must surface as http_error and be
        # retried, NOT be misreported as an identity_collision.
        self.assertEqual(failure.category, "http_error")
        self.assertEqual(failure.status, 500)
        self.assertEqual(len(self.import_posts()), 1)
        self.assertEqual(self.all_requests("PUT", "/api/v1/dataset/%d/refresh" % DATASET_ID), [])

    def test_dataset_create_identity_collision_detected_by_re_probe(self):
        # Every list lookup comes up empty: the uuid disambiguation and the
        # identity pre-flight before the import, and the re-probe after it.
        self.set_fixture(
            dataset_probes=[{"status": 404, "body": {"message": "Dataset not found"}}],
            dataset_list=[
                {"status": 200, "body": {"count": 0, "result": []}},
                {"status": 200, "body": {"count": 0, "result": []}},
                {"status": 200, "body": {"count": 0, "result": []}},
            ],
        )
        settings = {
            "kind": "dataset",
            "uuid": DATASET_UUID,
            "database_uuid": DATABASE_UUID,
            "table_name": "events",
        }
        failure = self.run_runner_failure(settings)

        # The import answered 200, but the post-import re-probe (list uuid
        # filter) finds nothing: a foreign dataset with the same (database,
        # catalog, schema, table) identity that the pre-flight could not see
        # absorbed the import unchanged, so our UUID was never created.
        self.assertEqual(failure.category, "identity_collision")
        self.assertEqual(failure.status, 404)
        self.assertEqual(len(self.import_posts()), 1)
        self.assertEqual(len(self.all_requests("GET", "/api/v1/dataset/")), 3)
        self.assertEqual(self.all_requests("PUT", "/api/v1/dataset/%d/refresh" % DATASET_ID), [])

    def test_dataset_update_60_resolves_uuid_via_list_and_int_route(self):
        # Superset 6.0 routes the dataset item GET as /<int:pk>, so the
        # UUID-keyed probe 404s even though the dataset exists. The uuid is
        # resolved through the list endpoint and the dataset is then probed
        # (and PUT) via the int route, which every version serves.
        self.set_fixture(
            dataset_probes=[
                {"status": 404, "body": {"message": "Dataset not found"}},
                {
                    "status": 200,
                    "body": {
                        "id": DATASET_ID,
                        "result": {"columns": [{"column_name": "id"}], "always_filter_main_dttm": True},
                    },
                },
            ],
            dataset_list=[
                {"status": 200, "body": {"count": 1, "result": [{"id": DATASET_ID, "uuid": DATASET_UUID}]}},
            ],
        )
        settings = {
            "kind": "dataset",
            "uuid": DATASET_UUID,
            "database_uuid": DATABASE_UUID,
            "table_name": "events",
            "sql": "SELECT id FROM events",
            "schema": "public",
        }
        out, _ = self.run_runner(settings)

        lists = self.all_requests("GET", "/api/v1/dataset/")
        self.assertEqual(len(lists), 1)
        self.assertEqual(
            urllib.parse.unquote(lists[0]["query"][2:]),
            "(filters:!((col:uuid,opr:eq,value:'%s')))" % DATASET_UUID,
        )
        # The int-route item GET resolved the dataset (no import POST was
        # ever needed) and the PUT went to the same int route. Two int-route
        # GETs are expected: the payload fetch feeding the PUT body, and
        # maybe_refresh_dataset's post-PUT columns check (columns populated,
        # so no refresh PUT follows).
        self.assertEqual(len(self.all_requests("GET", "/api/v1/dataset/%d" % DATASET_ID)), 2)
        self.assertEqual(self.import_posts(), [])
        put = self.single("PUT", "/api/v1/dataset/%d" % DATASET_ID)
        self.assert_authorized(put)
        self.assertEqual(
            put["json"],
            {
                "table_name": "events",
                "database_id": DATABASE_ID,
                "sql": "SELECT id FROM events",
                "schema": "public",
                "always_filter_main_dttm": True,
            },
        )
        for absent in ("uuid", "columns", "metrics", "editors"):
            with self.subTest(absent=absent):
                self.assertNotIn(absent, put["json"])
        self.assertEqual(self.all_requests("PUT", "/api/v1/dataset/%d/refresh" % DATASET_ID), [])
        self.assertIn("dataset updated: " + DATASET_UUID, out)

    def test_dataset_create_preflight_refuses_foreign_identity(self):
        # The pre-flight runs before any mutation: a foreign dataset claiming
        # the same (database, catalog, schema, table) identity -- same
        # table_name and database, different uuid -- is refused without
        # importing (on 6.0 the import hardcodes overwrite=True and would
        # rebind the foreign dataset's uuid, wiping its columns/metrics).
        self.set_fixture(
            dataset_probes=[{"status": 404, "body": {"message": "Dataset not found"}}],
            dataset_list=[
                {"status": 200, "body": {"count": 0, "result": []}},
                {
                    "status": 200,
                    "body": {
                        "count": 1,
                        "result": [
                            {
                                "id": 99,
                                "uuid": "9f8e7d6c-5b4a-4938-8271-6f5e4d3c2b1a",
                                "table_name": "events",
                                "schema": "public",
                                "database": {"id": DATABASE_ID, "database_name": "analytics"},
                            }
                        ],
                    },
                },
            ],
        )
        settings = {
            "kind": "dataset",
            "uuid": DATASET_UUID,
            "database_uuid": DATABASE_UUID,
            "table_name": "events",
            "schema": "public",
        }
        failure = self.run_runner_failure(settings)

        self.assertEqual(failure.category, "identity_collision")
        self.assertEqual(failure.status, 404)
        # The refusal happens BEFORE the import: no bundle was ever posted.
        self.assertEqual(self.import_posts(), [])
        # The pre-flight narrowed by table_name AND schema (both set in the
        # spec); the database is matched client-side via the nested row.
        preflight = self.all_requests("GET", "/api/v1/dataset/")[1]
        self.assertEqual(
            urllib.parse.unquote(preflight["query"][2:]),
            "(filters:!((col:table_name,opr:eq,value:'events')"
            "(col:schema,opr:eq,value:'public')))",
        )
        self.assertEqual(self.all_requests("PUT", "/api/v1/dataset/%d/refresh" % DATASET_ID), [])

    def test_dataset_create_preflight_unset_schema_matches_any(self):
        # Superset's import identity matcher drops keys the spec leaves
        # unset, so a spec without a schema collides with a foreign dataset
        # whose schema is set to anything -- the pre-flight mirrors that by
        # skipping the schema check when the spec omits it.
        self.set_fixture(
            dataset_probes=[{"status": 404, "body": {"message": "Dataset not found"}}],
            dataset_list=[
                {"status": 200, "body": {"count": 0, "result": []}},
                {
                    "status": 200,
                    "body": {
                        "count": 1,
                        "result": [
                            {
                                "id": 99,
                                "uuid": "9f8e7d6c-5b4a-4938-8271-6f5e4d3c2b1a",
                                "table_name": "events",
                                "schema": "public",
                                "database": {"id": DATABASE_ID, "database_name": "analytics"},
                            }
                        ],
                    },
                },
            ],
        )
        settings = {
            "kind": "dataset",
            "uuid": DATASET_UUID,
            "database_uuid": DATABASE_UUID,
            "table_name": "events",
        }
        failure = self.run_runner_failure(settings)

        self.assertEqual(failure.category, "identity_collision")
        self.assertEqual(failure.status, 404)
        self.assertEqual(self.import_posts(), [])
        # No schema filter is sent when the spec omits the schema.
        preflight = self.all_requests("GET", "/api/v1/dataset/")[1]
        self.assertEqual(
            urllib.parse.unquote(preflight["query"][2:]),
            "(filters:!((col:table_name,opr:eq,value:'events')))",
        )

    def test_dataset_create_preflight_schema_mismatch_proceeds_to_import(self):
        # A foreign dataset whose schema differs is NOT an identity match:
        # the pre-flight lets the import through and it creates our dataset.
        self.set_fixture(
            dataset_probes=[
                {"status": 404, "body": {"message": "Dataset not found"}},
                {"status": 200, "body": {"id": DATASET_ID, "result": {"columns": []}}},
            ],
            dataset_list=[
                {"status": 200, "body": {"count": 0, "result": []}},
                {
                    "status": 200,
                    "body": {
                        "count": 1,
                        "result": [
                            {
                                "id": 99,
                                "uuid": "9f8e7d6c-5b4a-4938-8271-6f5e4d3c2b1a",
                                "table_name": "events",
                                "schema": "staging",
                                "database": {"id": DATABASE_ID, "database_name": "analytics"},
                            }
                        ],
                    },
                },
                {"status": 200, "body": {"count": 1, "result": [{"id": DATASET_ID, "uuid": DATASET_UUID}]}},
            ],
        )
        settings = {
            "kind": "dataset",
            "uuid": DATASET_UUID,
            "database_uuid": DATABASE_UUID,
            "table_name": "events",
            "schema": "public",
        }
        out, _ = self.run_runner(settings)

        self.assertEqual(len(self.import_posts()), 1)
        self.single("PUT", "/api/v1/dataset/%d/refresh" % DATASET_ID)
        self.assertIn("dataset imported: " + DATASET_UUID, out)

    def test_dataset_uuid_lookup_failure_warns_and_imports(self):
        # A failing uuid disambiguation is a warning, not fatal: the runner
        # treats the dataset as unresolved and proceeds to the create path,
        # where the import POST is authoritative.
        self.set_fixture(
            dataset_probes=[
                {"status": 404, "body": {"message": "Dataset not found"}},
                {"status": 200, "body": {"id": DATASET_ID, "result": {"columns": []}}},
            ],
            dataset_list=[
                {"status": 500, "body": {"message": "boom"}},
                {"status": 200, "body": {"count": 0, "result": []}},
                {"status": 200, "body": {"count": 1, "result": [{"id": DATASET_ID, "uuid": DATASET_UUID}]}},
            ],
        )
        settings = {
            "kind": "dataset",
            "uuid": DATASET_UUID,
            "database_uuid": DATABASE_UUID,
            "table_name": "events",
        }
        out, err = self.run_runner(settings)

        self.assertIn("dataset uuid lookup failed: HTTP 500", err)
        self.assertEqual(len(self.import_posts()), 1)
        self.single("PUT", "/api/v1/dataset/%d/refresh" % DATASET_ID)
        self.assertIn("dataset imported: " + DATASET_UUID, out)

    def test_dataset_create_preflight_failure_warns_and_imports(self):
        # The identity pre-flight is a best-effort guard: an unresolvable
        # query is a warning and the import proceeds (on 6.1+ the import
        # itself then returns a foreign asset unchanged and the re-probe
        # reports identity_collision).
        self.set_fixture(
            dataset_probes=[
                {"status": 404, "body": {"message": "Dataset not found"}},
                {"status": 200, "body": {"id": DATASET_ID, "result": {"columns": []}}},
            ],
            dataset_list=[
                {"status": 200, "body": {"count": 0, "result": []}},
                {"status": 500, "body": {"message": "boom"}},
                {"status": 200, "body": {"count": 1, "result": [{"id": DATASET_ID, "uuid": DATASET_UUID}]}},
            ],
        )
        settings = {
            "kind": "dataset",
            "uuid": DATASET_UUID,
            "database_uuid": DATABASE_UUID,
            "table_name": "events",
        }
        out, err = self.run_runner(settings)

        self.assertIn("dataset identity pre-flight failed: HTTP 500", err)
        self.assertEqual(len(self.import_posts()), 1)
        self.single("PUT", "/api/v1/dataset/%d/refresh" % DATASET_ID)
        self.assertIn("dataset imported: " + DATASET_UUID, out)

    def test_dataset_uuid_lookup_never_mistakes_foreign_rows(self):
        # A server that cannot filter datasets by uuid (5.0) answers the
        # list query with unfiltered rows; a row whose uuid differs must
        # never be mistaken for the requested dataset. The dataset is
        # treated as absent and the create path runs, where the import POST
        # -- the authoritative answer -- reports the real failure.
        self.set_fixture(
            dataset_probes=[{"status": 404, "body": {"message": "Dataset not found"}}],
            dataset_list=[
                {
                    "status": 200,
                    "body": {
                        "count": 2,
                        "result": [
                            {"id": 1, "uuid": "11111111-1111-4111-8111-111111111111", "table_name": "events"},
                            {"id": 2, "uuid": "22222222-2222-4222-8222-222222222222", "table_name": "events"},
                        ],
                    },
                },
                {"status": 200, "body": {"count": 0, "result": []}},
            ],
            import_status=500,
        )
        settings = {
            "kind": "dataset",
            "uuid": DATASET_UUID,
            "database_uuid": DATABASE_UUID,
            "table_name": "events",
        }
        failure = self.run_runner_failure(settings)

        self.assertEqual(failure.category, "http_error")
        self.assertEqual(failure.status, 500)
        self.assertEqual(len(self.import_posts()), 1)
        # The non-matching rows were never mistaken for our dataset: no
        # int-route probe and no PUT ever happened.
        self.assertEqual(self.all_requests("GET", "/api/v1/dataset/%d" % DATASET_ID), [])
        self.assertEqual(self.all_requests("PUT", "/api/v1/dataset/%d" % DATASET_ID), [])
        self.assertEqual(self.all_requests("PUT", "/api/v1/dataset/%d/refresh" % DATASET_ID), [])

    def test_database_update_puts_real_credentials(self):
        private_key = (
            "-----BEGIN OPENSSH PRIVATE KEY-----\n"
            "b3BlbnNzaC1rZXktdjEAAAAABG9ja2Vycw==\n"
            "-----END OPENSSH PRIVATE KEY-----\n"
        )
        env = {
            "DATABASE_URI": "postgresql://svc_acc:Sup3r%21secret@db.example.com:5432/analytics",
            "SSH_TUNNEL": json.dumps({"server": "bastion.example.com", "port": "22", "username": "tunnel"}),
            "SSH_TUNNEL_PASSWORD": "tunnelpw",
            "SSH_TUNNEL_PRIVATE_KEY": "-----BEGIN OPENSSH PRIVATE KEY-----",
            "SSH_TUNNEL_PRIVATE_KEY_PASSWORD": "keypw",
            "ENCRYPTED_EXTRA_1": private_key,
            "ENCRYPTED_EXTRA_2": '{"service_name":"prod"}',
            "DB_HOST": "ignored.example.com",
        }
        settings = {
            "kind": "database",
            "uuid": DATABASE_UUID,
            "name": "analytics",
            "allow_dml": "true",
            "allow_file_upload": "false",
            "expose_in_sqllab": "true",
            "impersonate_user": "false",
            "superset_version": "6.1.0",
            "encrypted_extra_path_1": "$.credentials_info.private_key",
            "encrypted_extra_path_2": "$.parameters",
        }
        out, _ = self.run_runner(settings, env)

        put = self.single("PUT", "/api/v1/database/%d" % DATABASE_ID)
        self.assert_authorized(put)
        self.assertEqual(put["headers"].get("content-type"), "application/json")
        body = put["json"]
        self.assertEqual(
            body,
            {
                "database_name": "analytics",
                "sqlalchemy_uri": "postgresql://svc_acc:Sup3r%21secret@db.example.com:5432/analytics",
                "allow_dml": True,
                "allow_file_upload": False,
                "expose_in_sqllab": True,
                "impersonate_user": False,
                # The PUT carries the NESTED operator-managed document with
                # real values: the unparseable PEM string as a leaf string and
                # the JSON-parseable value as a nested object. Superset
                # replaces the stored encrypted_extra with this document.
                "masked_encrypted_extra": json.dumps(
                    {
                        "credentials_info": {"private_key": private_key},
                        "parameters": {"service_name": "prod"},
                    }
                ),
                "ssh_tunnel": {
                    "server": "bastion.example.com",
                    "port": "22",
                    "username": "tunnel",
                    "password": "tunnelpw",
                    "private_key": "-----BEGIN OPENSSH PRIVATE KEY-----",
                    "private_key_password": "keypw",
                },
            },
        )
        for absent in ("uuid", "extra", "is_managed_externally", "configuration_method"):
            with self.subTest(absent=absent):
                self.assertNotIn(absent, body)
        self.assertNotIn(superset_import_runner.PASSWORD_MASK, body["sqlalchemy_uri"])
        self.assertIn("database updated: " + DATABASE_UUID, out)

    def test_database_update_builds_uri_from_db_env_vars(self):
        env = {
            "DB_HOST": "postgres.default.svc",
            "DB_PORT": "5433",
            "DB_NAME": "superset db",
            "DB_USERNAME": "svc user",
            "DB_PASSWORD": "p@ss w%rd",
        }
        settings = {
            "kind": "database",
            "uuid": DATABASE_UUID,
            "name": "analytics",
            "engine": "postgresql+psycopg2",
            "host": "fallback.example.com",
            "port": "9999",
            "database": "fallback_db",
            "username": "fallback_user",
        }
        out, _ = self.run_runner(settings, env)

        body = self.single("PUT", "/api/v1/database/%d" % DATABASE_ID)["json"]
        self.assertEqual(
            body["sqlalchemy_uri"],
            "postgresql+psycopg2://svc%20user:p%40ss%20w%25rd@postgres.default.svc:5433/superset%20db",
        )
        self.assertNotIn("ssh_tunnel", body)
        self.assertNotIn("masked_encrypted_extra", body)
        self.assertIn("database updated: " + DATABASE_UUID, out)

    def test_database_create_imports_bundle_with_masked_uri(self):
        # The first lookup finds nothing (create path); the post-import
        # re-resolve must find the freshly created database.
        self.set_fixture(
            database_list=[
                {"count": 0, "result": []},
                {"count": 1, "result": [{"id": DATABASE_ID, "uuid": DATABASE_UUID}]},
            ],
        )
        env = {
            "DB_HOST": "postgres.default.svc",
            "DB_PORT": "5432",
            "DB_NAME": "superset",
            "DB_USERNAME": "svc_acc",
            "DB_PASSWORD": "p@ss",
            "SSH_TUNNEL": json.dumps({"server": "bastion.example.com", "port": "22"}),
            "SSH_TUNNEL_PASSWORD": "tunnelpw",
            "ENCRYPTED_EXTRA_1": "-----BEGIN OPENSSH PRIVATE KEY-----",
            "ENCRYPTED_EXTRA_2": '{"service_name":"prod"}',
            "ENCRYPTED_EXTRA_3": "12345",
        }
        settings = {
            "kind": "database",
            "uuid": DATABASE_UUID,
            "name": "analytics",
            "engine": "postgresql+psycopg2",
            "allow_dml": "true",
            "superset_version": "6.1.0",
            "encrypted_extra_path_1": "$.credentials_info.private_key",
            "encrypted_extra_path_2": "$.parameters",
            "encrypted_extra_path_3": "$.numeric",
        }
        out, _ = self.run_runner(settings, env)

        imported = self.only_multipart()
        self.assert_authorized(imported)
        fields = imported["fields"]
        self.assertEqual(fields["overwrite"], "false")
        self.assertNotIn("sparse", fields)
        self.assertEqual(json.loads(fields["passwords"]), {"databases/%s.yaml" % DATABASE_UUID: "p@ss"})
        self.assertEqual(
            json.loads(fields["ssh_tunnel_passwords"]),
            {"databases/%s.yaml" % DATABASE_UUID: "tunnelpw"},
        )
        self.assertEqual(json.loads(fields["ssh_tunnel_private_keys"]), {})
        self.assertEqual(json.loads(fields["ssh_tunnel_private_key_passwords"]), {})
        # Only values that did NOT coerce to a JSON object or array ride in
        # the secrets form field: the PEM (unparseable) and the numeric
        # string (scalar parse -- it stays the original raw string instead
        # of becoming a number); the object blob is placed inline in the
        # bundle document.
        self.assertEqual(
            json.loads(fields["encrypted_extra_secrets"]),
            {
                "databases/%s.yaml" % DATABASE_UUID: {
                    "$.credentials_info.private_key": "-----BEGIN OPENSSH PRIVATE KEY-----",
                    "$.numeric": "12345",
                }
            },
        )

        bundle = imported["bundle"]
        self.assertEqual(
            sorted(bundle),
            ["import/databases/%s.yaml" % DATABASE_UUID, "import/metadata.yaml"],
        )
        self.assertEqual(bundle["import/metadata.yaml"], json.dumps({"version": "1.0.0", "type": "assets"}))
        asset = json.loads(bundle["import/databases/%s.yaml" % DATABASE_UUID])
        self.assertEqual(
            asset,
            {
                "version": "1.0.0",
                "uuid": DATABASE_UUID,
                "database_name": "analytics",
                "sqlalchemy_uri": "postgresql+psycopg2://svc_acc:"
                + superset_import_runner.PASSWORD_MASK
                + "@postgres.default.svc:5432/superset",
                "extra": {},
                "ssh_tunnel": {"server": "bastion.example.com", "port": "22"},
                "allow_dml": True,
                # The masked document is NESTED: the PEM and scalar-parseable
                # leaves are PASSWORD_MASK (injected server-side from the
                # secrets form field), the object blob rides inline whole.
                "masked_encrypted_extra": json.dumps(
                    {
                        "credentials_info": {
                            "private_key": superset_import_runner.PASSWORD_MASK
                        },
                        "parameters": {"service_name": "prod"},
                        "numeric": superset_import_runner.PASSWORD_MASK,
                    }
                ),
            },
        )
        self.assertNotIn("p@ss", asset["sqlalchemy_uri"])
        self.assertNotIn("encrypted_extra", asset)
        self.assertIn("database imported: " + DATABASE_UUID, out)

    def test_database_create_pre_61_sends_plaintext_encrypted_extra(self):
        # Superset 6.0's import schema accepts only plaintext encrypted_extra:
        # no masked_encrypted_extra in the bundle and no non-empty secrets
        # form field (6.0 ignores unknown form fields anyway).
        self.set_fixture(
            database_list=[
                {"count": 0, "result": []},
                {"count": 1, "result": [{"id": DATABASE_ID, "uuid": DATABASE_UUID}]},
            ],
        )
        env = {
            "DB_HOST": "postgres.default.svc",
            "DB_PORT": "5432",
            "DB_NAME": "superset",
            "DB_USERNAME": "svc_acc",
            "DB_PASSWORD": "p@ss",
            "ENCRYPTED_EXTRA_1": "-----BEGIN OPENSSH PRIVATE KEY-----",
            "ENCRYPTED_EXTRA_2": '{"service_name":"prod"}',
        }
        settings = {
            "kind": "database",
            "uuid": DATABASE_UUID,
            "name": "analytics",
            "engine": "postgresql+psycopg2",
            "superset_version": "6.0.0",
            "encrypted_extra_path_1": "$.credentials_info.private_key",
            "encrypted_extra_path_2": "$.parameters",
        }
        out, _ = self.run_runner(settings, env)

        imported = self.only_multipart()
        fields = imported["fields"]
        self.assertEqual(
            json.loads(fields["encrypted_extra_secrets"]),
            {"databases/%s.yaml" % DATABASE_UUID: {}},
        )
        asset = json.loads(imported["bundle"]["import/databases/%s.yaml" % DATABASE_UUID])
        self.assertNotIn("masked_encrypted_extra", asset)
        self.assertEqual(
            json.loads(asset["encrypted_extra"]),
            {
                "credentials_info": {"private_key": "-----BEGIN OPENSSH PRIVATE KEY-----"},
                "parameters": {"service_name": "prod"},
            },
        )
        self.assertIn("database imported: " + DATABASE_UUID, out)

    def test_database_update_root_path_merges_object_value(self):
        # A root "$" path seeds the document base with its parsed JSON object;
        # a later entry grafts onto it. The parsed object rides inline
        # unmasked in both documents; only unparseable values get masked.
        # No superset_version is set: a missing version assumes 6.1+ (the
        # masked path). Entries are deliberately listed out of index order to
        # pin the deterministic index-ordered build via the serialized key
        # order.
        env = {
            "DB_HOST": "postgres.default.svc",
            "DB_PORT": "5432",
            "DB_NAME": "superset",
            "DB_USERNAME": "svc_acc",
            "DB_PASSWORD": "p@ss",
            "ENCRYPTED_EXTRA_2": "topsecret",
            "ENCRYPTED_EXTRA_1": '{"credentials_info": {"private_key": "pem-data"}}',
        }
        settings = {
            "kind": "database",
            "uuid": DATABASE_UUID,
            "name": "analytics",
            "engine": "postgresql+psycopg2",
            "encrypted_extra_path_1": "$",
            "encrypted_extra_path_2": "$.credentials_info.password",
        }
        out, _ = self.run_runner(settings, env)

        body = self.single("PUT", "/api/v1/database/%d" % DATABASE_ID)["json"]
        self.assertEqual(
            body["masked_encrypted_extra"],
            json.dumps({"credentials_info": {"private_key": "pem-data", "password": "topsecret"}}),
        )
        self.assertNotIn("encrypted_extra", body)
        self.assertIn("database updated: " + DATABASE_UUID, out)

    def test_database_update_bracket_paths_and_scalar_strings_stay_strings(self):
        # Bracket segments: quoted content is a string key (even all digits),
        # all-digit content is a list index. Only JSON objects and arrays
        # coerce to structured values: a scalar-parseable value ("12345")
        # stays the ORIGINAL raw string leaf (str(parsed) would be lossy:
        # True -> "True", 1.50 -> "1.5", quotes dropped), while an array
        # blob lands as a real JSON array.
        env = {
            "DB_HOST": "postgres.default.svc",
            "ENCRYPTED_EXTRA_1": "not-json",
            "ENCRYPTED_EXTRA_2": "12345",
            "ENCRYPTED_EXTRA_3": "digit-key",
            "ENCRYPTED_EXTRA_4": '["a","b"]',
        }
        settings = {
            "kind": "database",
            "uuid": DATABASE_UUID,
            "name": "analytics",
            "encrypted_extra_path_1": '$.a["b"]',
            "encrypted_extra_path_2": "$.list[0]",
            "encrypted_extra_path_3": '$.digits["1"]',
            "encrypted_extra_path_4": "$.array",
        }
        out, _ = self.run_runner(settings, env)

        body = self.single("PUT", "/api/v1/database/%d" % DATABASE_ID)["json"]
        self.assertEqual(
            json.loads(body["masked_encrypted_extra"]),
            {
                "a": {"b": "not-json"},
                "list": ["12345"],
                "digits": {"1": "digit-key"},
                "array": ["a", "b"],
            },
        )
        self.assertIn("database updated: " + DATABASE_UUID, out)

    def test_coerce_secret_value_only_containers_coerce(self):
        # Only JSON objects and arrays count as structured: dict/list values
        # are returned parsed with parsed_as_json=True; parse failures AND
        # scalar parses (number, bool, null, bare JSON string) fall back to
        # the ORIGINAL raw string, because str(parsed) would be lossy
        # ("true" -> "True", 1.50 -> "1.5", quotes dropped).
        cases = [
            ('{"service_name": "prod"}', {"service_name": "prod"}, True),
            ('["a", "b"]', ["a", "b"], True),
            ("12345", "12345", False),
            ("1.50", "1.50", False),
            ("true", "true", False),
            ("null", "null", False),
            ('"quoted string"', '"quoted string"', False),
            ("not-json", "not-json", False),
        ]
        for raw, coerced, parsed_as_json in cases:
            with self.subTest(raw=raw):
                self.assertEqual(
                    superset_import_runner.coerce_secret_value(raw),
                    (coerced, parsed_as_json),
                )

    def test_database_encrypted_extra_configuration_errors(self):
        # Invalid encryptedExtraFrom configuration is terminal for the
        # current checksum: it surfaces as config_error (the no-retry
        # category) and the documents are built before any HTTP traffic, so
        # not even the login request happens.
        base_settings = {"kind": "database", "uuid": DATABASE_UUID, "name": "analytics"}
        cases = [
            (
                "conflicting paths",
                {"ENCRYPTED_EXTRA_1": "leaf", "ENCRYPTED_EXTRA_2": "deep"},
                {"encrypted_extra_path_1": "$.a", "encrypted_extra_path_2": "$.a.b"},
            ),
            (
                "duplicate path",
                {"ENCRYPTED_EXTRA_1": "one", "ENCRYPTED_EXTRA_2": "two"},
                {"encrypted_extra_path_1": "$.a", "encrypted_extra_path_2": "$.a"},
            ),
            (
                "leaf overwrite",
                {"ENCRYPTED_EXTRA_1": '{"a": {"b": 1}}', "ENCRYPTED_EXTRA_2": "leaf"},
                {"encrypted_extra_path_1": "$.a.b", "encrypted_extra_path_2": "$.a"},
            ),
            (
                "list index out of range",
                {"ENCRYPTED_EXTRA_1": "value"},
                {"encrypted_extra_path_1": "$.a[2]"},
            ),
            (
                "missing path setting",
                {"ENCRYPTED_EXTRA_3": "value"},
                {},
            ),
            (
                "invalid JSONPath",
                {"ENCRYPTED_EXTRA_1": "value"},
                {"encrypted_extra_path_1": "a.b"},
            ),
            (
                "root value is not a JSON object",
                {"ENCRYPTED_EXTRA_1": "scalar"},
                {"encrypted_extra_path_1": "$"},
            ),
        ]
        for description, env, extra_settings in cases:
            with self.subTest(description=description):
                settings = dict(base_settings)
                settings.update(extra_settings)
                failure = self.run_runner_failure(settings, env)

                self.assertEqual(failure.category, "config_error")
                self.assertEqual(failure.status, 400)
                self.assertEqual(
                    superset_import_runner.classify_failure(failure), "config_error"
                )
                self.assertEqual(self.requests, [])

    def test_database_create_identity_collision_detected_by_re_resolve(self):
        # Both lookups come up empty: the pre-import check and the
        # post-import re-resolve.
        self.set_fixture(
            database_list=[
                {"count": 0, "result": []},
                {"count": 0, "result": []},
            ],
        )
        settings = {
            "kind": "database",
            "uuid": DATABASE_UUID,
            "name": "analytics",
            "engine": "postgresql+psycopg2",
        }
        failure = self.run_runner_failure(settings)

        # The import answered 200, but the empty re-resolve proves our UUID
        # was never created: Superset silently updated a same-name database
        # in place instead.
        self.assertEqual(failure.category, "identity_collision")
        self.assertEqual(failure.status, "unknown")
        self.assertEqual(len(self.import_posts()), 1)
        self.assertEqual(len(self.all_requests("GET", "/api/v1/database/")), 2)

    def test_database_lookup_uses_rison_uuid_filter(self):
        settings = {
            "kind": "database",
            "uuid": DATABASE_UUID,
            "name": "analytics",
            "engine": "postgresql+psycopg2",
        }
        self.run_runner(settings)

        lookup = self.single("GET", "/api/v1/database/")
        self.assertTrue(lookup["query"].startswith("q="), lookup["query"])
        self.assertEqual(
            urllib.parse.unquote(lookup["query"][2:]),
            "(filters:!((col:uuid,opr:eq,value:'%s')))" % DATABASE_UUID,
        )

    def test_database_put_rejection_raises_http_error(self):
        self.set_fixture(database_put_status=422)
        env = {"DATABASE_URI": "postgresql://svc_acc:secret@db.example.com:5432/analytics"}
        settings = {"kind": "database", "uuid": DATABASE_UUID, "name": "analytics"}
        failure = self.run_runner_failure(settings, env)

        self.assertEqual(failure.category, "http_error")
        self.assertEqual(failure.status, 422)
        self.assertEqual(self.import_posts(), [])

    def test_classify_failure(self):
        # 4xx responses are user-side configuration errors (retrying cannot
        # fix them) except the transient 408/429; everything else keeps its
        # own category, including an explicit config_error raised for invalid
        # encryptedExtraFrom configuration.
        cases = [
            (("http_error", 404), "config_error"),
            (("http_error", 401), "config_error"),
            (("http_error", 422), "config_error"),
            (("http_error", 408), "http_error"),
            (("http_error", 429), "http_error"),
            (("http_error", 500), "http_error"),
            (("config_error", 400), "config_error"),
            (("connection_error", "unknown"), "connection_error"),
            (("identity_collision", 404), "identity_collision"),
        ]
        for (category, status), expected in cases:
            with self.subTest(category=category, status=status):
                failure = superset_import_runner.ImportFailure(category, status)
                self.assertEqual(superset_import_runner.classify_failure(failure), expected)

    def test_write_termination_message(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            log_path = os.path.join(tmpdir, "termination-log")
            unwritable = os.path.join(tmpdir, "missing-directory", "termination-log")
            with mock.patch.object(superset_import_runner, "TERMINATION_LOG_PATH", log_path):
                superset_import_runner.write_termination_message(
                    {"category": "config_error", "status": 401}
                )
            with open(log_path) as written:
                self.assertEqual(json.load(written), {"category": "config_error", "status": 401})
            # A path whose directory does not exist cannot be opened; the
            # OSError is swallowed because writing the log is best-effort.
            with mock.patch.object(superset_import_runner, "TERMINATION_LOG_PATH", unwritable):
                superset_import_runner.write_termination_message(
                    {"category": "http_error", "status": 500}
                )


if __name__ == "__main__":
    unittest.main()
