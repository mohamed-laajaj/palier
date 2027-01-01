"""Public HTTP/WS surfaces, including slow consumers and process recovery."""

from __future__ import annotations

import base64
import csv
import io
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import pytest
from test_auth import live_server
from test_server_boundaries import SERVER, _app, _get, _run, _send
from websockets.exceptions import InvalidStatus
from websockets.sync.client import connect

pytestmark = pytest.mark.skipif(
    not SERVER.is_file(), reason="build the release binary first"
)


def _settled(ws):
    output, run = _run(ws)
    while run["native"].get("pending"):
        more, run = _run(ws)
        output.extend(more)
    return {element["id"]: element for element in output}


def test_remote_wide_decimal_survives_arrow_sort_page_and_csv(tmp_path):
    pytest.importorskip("duckdb")
    script = """
        import datetime as dt
        from decimal import Decimal
        import palier as p
        import pyarrow as pa

        async def unused(*args):
            raise AssertionError

        async def synthetic(statement, ctx, consume):
            table = pa.table({
                "day": [dt.date(2026,1,1), dt.date(2026,1,2)],
                "amount": pa.array([Decimal("12.000000001"), Decimal("11.999999999")], type=pa.decimal128(38,9)),
                "wide": pa.array([Decimal("10203040506070809000123456789.012345678901234567890123456789"),
                                  Decimal("1e-38")], type=pa.decimal256(76,38)),
                "record": [{"k":"abc"}, None],
            })
            return consume(table.schema, table.to_batches())

        source = p.sql.Source("bigquery", "fake", unused, stream=synthetic)
        p.table(p.data(source), remote=True, key="typed")
    """
    with _app(tmp_path, script) as url, connect(url.replace("http:", "ws:") + "/ws") as ws:
        sid = json.loads(ws.recv(timeout=5))["sid"]
        ref = _settled(ws)["k:typed"]["props"]["ref"]
        path = f"{url}/table/{sid}/{ref}"
        rows = json.loads(_get(path + "?sort=2&limit=2"))["rows"]
        body = _get(path + "/export?format=csv&sort=2").decode()
        assert rows[0] == ["2026-01-02", "11.999999999", "0." + "0" * 37 + "1", None]
        assert rows[1][2] == "10203040506070809000123456789.01234567890123456789012345678900000000"
        assert "abc" in rows[1][3]
        assert list(csv.reader(io.StringIO(body)))[1:] == [[v or "" for v in row] for row in rows]


def test_remote_snapshot_pagination_selection_and_http_credit(tmp_path):
    db = pytest.importorskip("duckdb")
    with db.connect(str(tmp_path / "data.db")) as con:
        con.execute("""CREATE TABLE samples AS
            SELECT i AS id,'line-'||i AS label, repeat('w',100) AS pad FROM range(100019) t(i)""")
    script = """
        import palier as p
        live=p.toggle("Table", key="live")
        p.text(p.derived(lambda: str(live())))
        @p.view
        def content():
            if live():
                data=p.data(p.sql.duckdb("samples",database="data.db",snapshot=True))
                result=p.table(data.sort("id"),row_key="id",key="table",remote=True)
                p.text(p.derived(lambda: str(result.selection().keys)))
    """
    with _app(tmp_path, script) as url:
        endpoint = url.replace("http:", "ws:") + "/ws"
        with connect(endpoint) as a, connect(endpoint) as b:
            sid = json.loads(a.recv(timeout=5))["sid"]
            other = json.loads(b.recv(timeout=5))["sid"]
            _settled(a)
            _settled(b)
            _send(a, {"k:live": True})
            table = _settled(a)["k:table"]["props"]
            assert (
                table["rows"] == 100019
                and table["remote"]
                and table["selection_limit"] == 256
            )
            ref = table["ref"]
            base = f"{url}/table/{sid}/{ref}"
            page = json.loads(_get(base + "?offset=100000&limit=3&sort=0&desc=true"))
            assert [int(r[0]) for r in page["rows"]] == [18, 17, 16]
            assert page["indices"] == [18, 17, 16]
            for bad, status in [
                (base.replace(sid, other), 404),
                (base + "/export?format=pdf", 400),
            ]:
                with pytest.raises(urllib.error.HTTPError) as err:
                    _get(bad)
                assert err.value.code == status

            def choose(rows, version=ref):
                return {
                    "k:table": {"selection": {"rows": rows}, "data_version": version}
                }

            for value in (
                choose([17, 17]),
                choose([18], "stale"),
                choose(list(range(257))),
                choose([5000]),
            ):
                _, rejected = _run(a, value)
                assert rejected["rejected"] == "invalid_input"
            accepted, _ = _run(a, choose([18, 16]))
            assert any(o["props"].get("body") == "(16, 18)" for o in accepted)
            # Replace the source after the page: export must not see the new data.
            with db.connect(str(tmp_path / "data.db")) as con:
                con.execute("DELETE FROM samples WHERE id > 50")
            filtered = json.loads(
                _get(base + "?q=line-1000&sort=0&desc=true&limit=200")
            )
            exported = _get(
                base + "/export?format=csv&q=line-1000&sort=0&desc=true"
            ).decode()
            lines = list(csv.reader(io.StringIO(exported)))
            assert len(lines) == 1 + filtered["total"] and lines[1:] == filtered["rows"]
            # One archive crosses both Arrow boundaries (2,048 rows) and
            # multiple HTTP body polls within each lot. Verify its true end.
            import openpyxl

            xlsx = _get(base + "/export?format=xlsx&q=line-1&sort=0&desc=true")
            book = openpyxl.load_workbook(io.BytesIO(xlsx), read_only=True)
            sheet = book.active
            rows = sheet.values
            assert next(rows) == ("id", "label", "pad")
            expected = [n for n in range(100018, -1, -1) if str(n).startswith("1")]
            assert sheet.max_row == 1 + len(expected)
            assert [int(r[0]) for r in rows] == expected
            book.close()
            # Stall a real HTTP socket. Another session continues to commit.
            for _ in range(5):
                with urllib.request.urlopen(
                    base + "/export?format=csv", timeout=8
                ) as slow:
                    assert slow.read(12).startswith(b"id,label,pad")
                    _elements, run = _run(b, {"k:live": False})
                    assert not run.get("rejected")
            response = _get(base + "/export?format=csv&sort=0&desc=true")
            assert (
                response.count(b"id,label,pad") == 1
                and response.count(b"\r\n") == 100020
            )
            assert b"100018,line-100018" in response[:200]
            _run(a, {"k:live": False})
            with pytest.raises(urllib.error.HTTPError) as err:
                _get(base)
            assert err.value.code == 404


def test_upload_requires_a_live_control_and_file_receipt(tmp_path):
    script = """
        import palier as p
        f=p.upload("Document",key="doc",max_bytes=11)
        p.text(p.derived(lambda: f().name+":"+f().read().decode() if f() else "empty"))
    """
    with (
        _app(tmp_path, script) as url,
        connect(url.replace("http:", "ws:") + "/ws") as ws,
    ):
        sid = json.loads(ws.recv(timeout=5))["sid"]
        token = _settled(ws)["k:doc"]["props"]["token"]
        endpoint = url + "/upload/" + sid
        query = "?" + urllib.parse.urlencode(
            {"control": "k:doc", "token": token, "name": "input.txt"}
        )
        for path, size, status in [("", 1, 404), (query, 12, 413)]:
            with pytest.raises(urllib.error.HTTPError) as err:
                urllib.request.urlopen(endpoint + path, b"a" * size)
            assert err.value.code == status
        with urllib.request.urlopen(endpoint + query, b"abc") as response:
            receipt = json.load(response)
        _, run = _run(ws, {"k:doc": "not-issued"})
        assert run["rejected"] == "invalid_input"
        elements, _ = _run(ws, {"k:doc": receipt["id"]})
        assert any(o["props"].get("body") == "input.txt:abc" for o in elements)


@pytest.mark.parametrize("isolated", ["0", "1"])
def test_checkpoint_restores_filter_not_command(tmp_path, isolated):
    script = """
        import os, palier as p
        seen=p.input("Note",key="note")
        p.input("Unnamed")
        flag=p.state(False)
        @p.command
        def open_panel():
            flag.set(True)
        p.button("Open",key="open",command=open_panel)
        @p.view
        def panel():
            if flag():
                p.input("Detail",key="detail")
        @p.command
        def crash():
            from pathlib import Path
            result = Path(os.environ["PALIER_RESULT_DIR"]) / "partial.parquet"
            result.write_bytes(b"partial")
            Path("old-result").write_text(str(result))
            with open("runs","a") as out: out.write("x")
            os._exit(5)
        p.button("Crash",key="crash",command=crash)
        p.text(seen)
    """
    with (
        _app(tmp_path, script, PALIER_ISOLATE_SESSIONS=isolated) as url,
        connect(url.replace("http:", "ws:") + "/ws") as ws,
    ):
        initial = _settled(ws)
        unnamed = next(k for k, op in initial.items() if op["props"].get("label") == "Unnamed")
        _run(ws, {"k:open": True})
        _run(ws, {"k:note": "kept", unnamed: "implicit", "k:detail": "nested"})
        _send(ws, {"k:crash": True})
        ops, run = _run(ws)
        assert any(o["props"].get("body") == "kept" for o in ops)
        fields = {o["id"]: o["props"].get("value") for o in ops}
        assert fields[unnamed] == "implicit" and fields["k:detail"] == "nested"
        assert run["restored"] and (tmp_path / "runs").read_text() == "x"
        assert not Path((tmp_path / "old-result").read_text()).exists()


def test_jwks_rs256_real_signature_and_metrics_token(tmp_path):
    rsa = pytest.importorskip("cryptography.hazmat.primitives.asymmetric.rsa")
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding

    signing = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pub = signing.public_key().public_numbers()

    def b64(data):
        if isinstance(data, int):
            data = data.to_bytes((data.bit_length() + 7) // 8, "big")
        if isinstance(data, dict):
            data = json.dumps(data).encode()
        return base64.urlsafe_b64encode(data).rstrip(b"=").decode()

    keys = tmp_path / "keys.json"
    keys.write_text(
        json.dumps(
            {
                "keys": [
                    {
                        "kid": "dev",
                        "alg": "RS256",
                        "kty": "RSA",
                        "n": b64(pub.n),
                        "e": b64(pub.e),
                    }
                ]
            }
        )
    )
    script = tmp_path / "app.py"
    script.write_text('import palier as p\np.text("OK")')
    env = {
        "PALIER_AUTH_MODE": "jwt",
        "PALIER_JWKS_FILE": str(keys),
        "PALIER_JWT_AUDIENCE": "app",
        "PALIER_JWT_ISSUER": "palier-test",
        "PALIER_METRICS_TOKEN": "test-only",
    }

    def token(kid, aud):
        body = (
            b64({"kid": kid, "alg": "RS256"})
            + "."
            + b64(
                {
                    "sub": "u",
                    "iss": "palier-test",
                    "aud": aud,
                    "exp": int(time.time()) + 600,
                }
            )
        )
        return (
            body
            + "."
            + b64(signing.sign(body.encode(), padding.PKCS1v15(), hashes.SHA256()))
        )

    with live_server(script, extra_env=env) as port:
        url = f"ws://127.0.0.1:{port}/ws"
        with connect(
            url, additional_headers={"Authorization": "Bearer " + token("dev", ["app"])}
        ) as ws:
            assert _settled(ws)["v:0"]["props"]["body"] == "OK"
        for jwt in (token("other", "app"), token("dev", "other")):
            with pytest.raises(InvalidStatus):
                connect(url, additional_headers={"Authorization": "Bearer " + jwt})
        stats = f"http://127.0.0.1:{port}/metrics"
        with pytest.raises(urllib.error.HTTPError) as err:
            _get(stats)
        assert err.value.code == 403
        assert "ready_workers" in json.loads(
            _get(
                urllib.request.Request(
                    stats, headers={"Authorization": "Bearer test-only"}
                )
            )
        )


def test_prefixed_application_assets_socket_and_frame_policy(tmp_path):
    script = tmp_path / "subpath.py"
    script.write_text('import palier as p\np.input("Region",url="r",key="region")')
    env = {
        "PALIER_BASE_PATH": "/pilotage/",
        "PALIER_FRAME_ANCESTORS": "https://portal.example.org",
    }
    with live_server(script, extra_env=env) as port:
        origin = f"http://127.0.0.1:{port}"
        with urllib.request.urlopen(origin + "/pilotage?r=Nord", timeout=5) as response:
            assert response.url == origin + "/pilotage/?r=Nord"
            assert (
                "frame-ancestors https://portal.example.org"
                in response.headers["Content-Security-Policy"]
            )
            page = response.read().decode()
            assert 'src="/pilotage/app.js"' in page and '"/pilotage/>' not in page
        assert b"/pilotage/fonts/" in _get(origin + "/pilotage/style.css")
        with pytest.raises(urllib.error.HTTPError) as err:
            _get(origin + "/app.js")
        assert err.value.code == 404
        with connect(f"ws://127.0.0.1:{port}/pilotage/ws?r=Nord") as ws:
            assert json.loads(ws.recv(timeout=5))["sid"]
            assert _settled(ws)["k:region"]["props"]["value"] == "Nord"


def test_remote_excel_preflight_uses_the_filtered_snapshot(tmp_path):
    pytest.importorskip("duckdb")
    import openpyxl

    script = """
        import palier as p
        d = p.sql.query(p.sql.duckdb(database=":memory:"),
            "select i as id, case when i=8000 then 'bad-' || repeat('🙃',16384) else 'ok' end label_ from range(1048576) t(i)")
        t = p.table(d,remote=True,key="t")
        p.download("Excel",data=t.filtered,format="xlsx")
    """
    with (
        _app(tmp_path, script) as url,
        connect(url.replace("http:", "ws:") + "/ws") as ws,
    ):
        sid = json.loads(ws.recv(timeout=5))["sid"]
        ref = _settled(ws)["k:t"]["props"]["ref"]
        endpoint = f"{url}/table/{sid}/{ref}/export?format=xlsx"
        for query in ("", "&q=bad-"):
            with pytest.raises(urllib.error.HTTPError) as err:
                _get(endpoint + query)
            assert err.value.code == 400 and b"CSV" in err.value.read()
        for query, n in [("&q=1048575", 1), ("&q=not-here", 0)]:
            data = _get(endpoint + query)
            workbook = openpyxl.load_workbook(io.BytesIO(data), read_only=True)
            assert workbook.active.max_row == n + 1
            assert len(list(workbook.active.values)) == n + 1
            workbook.close()


def test_reconnect_uses_current_url_and_replaces_expired_result_before_idle(tmp_path):
    pytest.importorskip("duckdb")
    source = """
        import palier as p
        r = p.select("Region", ["N","S"], url="region", key="region")
        p.metric("Selected", r)
        c = p.sql.duckdb(database=":memory:", result_ttl=1)
        p.table(p.sql.query(c, "SELECT i AS id FROM range(1000) t(i)"), remote=True, key="t")
    """
    with _app(tmp_path, source, PALIER_WATCH="0") as url:
        endpoint = url.replace("http:", "ws:") + "/ws"
        with connect(endpoint + "?region=N") as ws:
            sid = json.loads(ws.recv(timeout=5))["sid"]
            initial = _settled(ws)
            assert initial["k:region"]["props"]["url_bound"]
            ref = initial["k:t"]["props"]["ref"]
            base = f"{url}/table/{sid}/"
            assert json.loads(_get(base + ref))["total"] == 1000
            time.sleep(1.05)
            with pytest.raises(urllib.error.HTTPError) as expired:
                _get(base + ref)
            assert expired.value.code == 410
        with connect(endpoint + "?region=S&sid=" + sid) as ws:
            assert json.loads(ws.recv(timeout=5))["resumed"]
            snapshot = json.loads(ws.recv(timeout=5))
            assert snapshot["op"] == "snapshot" and snapshot["run"]["busy"]
            assert snapshot["query"] is None
            changed = _settled(ws)
            assert changed["k:region"]["props"]["value"] == "S"
            assert any(o["kind"] == "metric" and o["props"]["value"] == "S" for o in changed.values())
            new = changed["k:t"]["props"]["ref"]
            assert new != ref and json.loads(_get(base + new))["total"] == 1000


def test_stalled_readers_lose_export_permits_without_closing_sockets(tmp_path):
    import socket
    from contextlib import ExitStack

    pytest.importorskip("duckdb")
    source = """
        import palier as p
        conn = p.sql.duckdb(database=":memory:")
        d = p.sql.query(conn, "SELECT i AS id, repeat('w', 200) AS pad FROM range(160000) t(i)")
        p.table(d, remote=True, key="t")
    """
    with _app(tmp_path, source, PALIER_EXPORT_IDLE_MS="1500") as url, ExitStack() as stack:
        endpoint = url.replace("http:", "ws:") + "/ws"
        host = urllib.parse.urlsplit(url)
        paths = []
        for _ in range(2):
            ws = stack.enter_context(connect(endpoint))
            sid = json.loads(ws.recv(timeout=5))["sid"]
            ref = _settled(ws)["k:t"]["props"]["ref"]
            paths.append(f"/table/{sid}/{ref}/export?format=csv")

        def stalled(path):
            sock = stack.enter_context(socket.socket())
            sock.settimeout(8)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
            sock.connect((host.hostname, host.port))
            sock.sendall(f"GET {path} HTTP/1.1\r\nHost: {host.netloc}\r\n\r\n".encode())
            return int(sock.recv(64).split()[1])

        assert [stalled(paths[0]) for _ in range(3)] == [200, 200, 429]
        assert [stalled(paths[1]) for _ in range(2)] == [200, 200]

        def active():
            return json.loads(_get(url + "/metrics"))["active_remote_exports"]

        assert active() == 4
        deadline = time.monotonic() + 10
        while active() and time.monotonic() < deadline:
            time.sleep(.05)
        assert active() == 0
        assert _get(url + paths[0] + "&q=159999").startswith(b"id,pad\r\n159999,")
