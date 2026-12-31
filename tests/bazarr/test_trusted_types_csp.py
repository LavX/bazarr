from flask import Flask, Response, request


def test_with_trusted_types_csp_appends_missing_directives():
    from app.app import _with_trusted_types_csp

    assert (
        _with_trusted_types_csp(None)
        == "require-trusted-types-for 'script'; trusted-types default bazarr-sami-parser"
    )
    assert (
        _with_trusted_types_csp("frame-src 'self'")
        == "frame-src 'self'; require-trusted-types-for 'script'; trusted-types default bazarr-sami-parser"
    )
    assert (
        _with_trusted_types_csp(
            "frame-src 'self'; require-trusted-types-for 'script'; trusted-types custom"
        )
        == "frame-src 'self'; require-trusted-types-for 'script'; trusted-types custom"
    )


def test_apply_trusted_types_csp_enforces_on_spa_html_only():
    from app.app import apply_trusted_types_csp

    app = Flask(__name__)

    @app.after_request
    def _after(response):
        return apply_trusted_types_csp(response, request.path)

    @app.route("/")
    def spa():
        resp = Response("<html></html>", mimetype="text/html")
        resp.headers["Content-Security-Policy"] = "frame-src 'self'"
        return resp

    @app.route("/plugin-frame")
    def plugin_frame():
        resp = Response("<html></html>", mimetype="text/html")
        resp.headers["Content-Security-Policy"] = (
            "default-src 'none'; sandbox allow-scripts"
        )
        return resp

    @app.route("/api/data")
    def api_data():
        return {"ok": True}

    @app.route("/api/")
    def swagger_root():
        return Response("<html></html>", mimetype="text/html")

    @app.route("/api/swaggerui/index.html")
    def swagger_ui():
        return Response("<html></html>", mimetype="text/html")

    client = app.test_client()

    spa_resp = client.get("/")
    csp = spa_resp.headers["Content-Security-Policy"]
    assert "frame-src 'self'" in csp
    assert "require-trusted-types-for 'script'" in csp
    assert "trusted-types default bazarr-sami-parser" in csp

    plugin_resp = client.get("/plugin-frame")
    assert (
        plugin_resp.headers["Content-Security-Policy"]
        == "default-src 'none'; sandbox allow-scripts"
    )

    api_resp = client.get("/api/data")
    assert "Content-Security-Policy" not in api_resp.headers

    assert "Content-Security-Policy" not in client.get("/api/").headers
    assert (
        "Content-Security-Policy" not in client.get("/api/swaggerui/index.html").headers
    )
