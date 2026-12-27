"""Trusted launcher. Run from a private installation outside the git checkout."""

import argparse
import json
import os
from pathlib import Path
import sys
from contextlib import ExitStack
import tempfile

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ops import publishing


def legacy_guard(app, cfg, effective):
    # Old loaders reject a roles key. Protect these sessions if credentials
    # change while a pre-migration release is running after rollback.
    from flask import abort, request, session

    pinned = {
        code: cfg["legacy_roles"][code]
        for spec in effective.values()
        if "roles" not in spec
        for code in spec["codes"]
    }
    if pinned:

        @app.before_request
        def verify_role():
            code = session.get("credential_id")
            if (
                code in pinned
                and session.get("role") != pinned[code]
                and request.path not in ("/api/login", "/api/logout")
            ):
                abort(403)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("config", type=Path)
    parser.add_argument("--stage", type=Path, help="isolated runtime")
    parser.add_argument("--code", type=Path)
    options = parser.parse_args()
    cfg = json.loads(options.config.read_text())
    state = Path(cfg["state"])
    release = (options.code or state / "current").resolve(strict=True)
    runtime = (options.stage or Path(cfg["runtime"])).resolve(strict=True)
    if options.stage and runtime == Path(cfg["runtime"]).resolve():
        raise SystemExit("Refusing to stage with production storage")
    managed = publishing.configured(cfg)
    os.chdir(release)
    sys.path.insert(0, str(release))
    os.environ.update(cfg["settings"], WORKBENCH_RUNTIME=str(runtime), WORKBENCH_RELEASE=release.name)
    binding = state / "bindings" / (release.name + ".json")
    if not options.stage and release.name != "legacy":
        os.environ["WORKBENCH_BINDINGS"] = str(binding.resolve(strict=True))
    from server import create_app
    from waitress import serve

    with ExitStack() as stack:
        effective = {}
        if release.name == "legacy":
            # A legacy baseline never gets a live manual projects file.
            tmp = stack.enter_context(tempfile.NamedTemporaryFile("w", dir=state))
            tmp.write("{}")
            tmp.flush()
            os.environ["WORKBENCH_BINDINGS"] = tmp.name
        if not options.stage and release.name != "legacy":
            # A previous release might grant a now-revoked role. Always narrow
            # the effective view at process startup without rewriting history.
            snapshot = publishing.load(binding)
            effective = publishing.restricted(cfg, snapshot, release=release.name)
            if effective != snapshot:
                tmp = stack.enter_context(tempfile.NamedTemporaryFile("w", dir=state))
                json.dump(effective, tmp)
                tmp.flush()
                os.environ["WORKBENCH_BINDINGS"] = tmp.name
        app = create_app(runtime_dir=runtime)
        if managed:
            legacy_guard(app, cfg, effective)
    if Path(app.extensions["workbench_runtime"]) != runtime:
        raise RuntimeError("Incorrect serving runtime")
    if release.name == "legacy":

        @app.get("/api/projects")
        def legacy_projects():
            return {"projects": []}

        @app.get("/healthz")
        def legacy_health():
            return {"release": "legacy", "status": "ok"}

    listeners = ["127.0.0.1:" + str(cfg["stage_port"])] if options.stage else cfg["listen"]
    serve(app, listen=" ".join(listeners), threads=12, clear_untrusted_proxy_headers=False)


if __name__ == "__main__":
    main()
