"""Disposable end-to-end release fixture: real Git and loopback, no production adapters."""

from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from threading import Thread
from urllib.error import HTTPError
from urllib.request import ProxyHandler, build_opener

from evals.shiko_staging_autonomy import Evidence, Rehearsal


def run_pilot(*, fail_health=False, deny_review=False):
    with TemporaryDirectory(prefix="shiko-staging-fixture-") as tmp:
        root = Path(tmp)
        repo = root / "repo"
        repo.mkdir()
        env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "WINDIR", "PATHEXT")
               if k in os.environ}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
                   GIT_TERMINAL_PROMPT="0", HOME=str(root))

        def git(*args):
            return subprocess.check_output(
                ["git", "-c", f"core.hooksPath={root / 'no-hooks'}", *args],
                cwd=repo, env=env, stderr=subprocess.STDOUT, text=True, timeout=10,
            ).strip()

        def commit(author, subject):
            git("-c", f"user.name={author}", "-c", f"user.email={author}@fixture.invalid",
                "commit", "-qm", subject)
            return git("rev-parse", "HEAD")

        git("init", "-q", "-b", "staging")
        fixture = repo / "service.json"
        fixture.write_text('{"revision":"previous","healthy":true}', encoding="utf-8")
        git("add", "service.json")
        base = commit("fixture-release", "Initial staging fixture")
        git("switch", "-qc", "candidate")
        fixture.write_text(json.dumps({"revision": "candidate", "healthy": not fail_health}),
                           encoding="utf-8")
        git("add", "service.json")
        candidate = commit("fixture-dev", "Test staging update")
        git("switch", "-q", "staging")
        if git("remote"):
            raise RuntimeError("fixture must not have a remote")

        evidence = Evidence(
            revision=candidate, reviewed_revision=candidate, tested_revision=candidate,
            base_revision=base, tested_base=base, merged_from=candidate, merged_base=base,
            current_target=base, rollback_artifact=base,
            verdict="hold" if deny_review else "pass",
        )
        if Rehearsal().run(evidence)[0] != "would-merge":
            if git("rev-parse", "HEAD") != base:
                raise RuntimeError("denied candidate altered staging branch")
            return {"result": "review-held", "merged": False, "deployed": False}

        git("-c", "user.name=fixture-release", "-c",
            "user.email=fixture-release@fixture.invalid", "merge", "--no-ff", "-qm",
            "Fixture staging merge", candidate)
        merged = git("rev-parse", "HEAD")
        if git("rev-parse", "HEAD^1", "HEAD^2").splitlines() != [base, candidate]:
            raise RuntimeError("merge receipt does not match candidate and base")
        if Rehearsal().run(replace(
            evidence, merged_revision=merged, artifact_revision=merged,
        ))[1] != "would-deploy-to-fixture-staging":
            raise RuntimeError("release evidence was not accepted")

        active = root / "active.json"

        def deploy(revision):
            payload = json.loads(git("show", f"{revision}:service.json"))
            payload["commit"] = revision
            incoming = root / "incoming.json"
            incoming.write_text(json.dumps(payload), encoding="utf-8")
            incoming.replace(active)

        class Health(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path != "/health":
                    self.send_error(404)
                    return
                data = active.read_bytes()
                self.send_response(200 if json.loads(data)["healthy"] else 503)
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *_):
                pass

        deploy(base)
        with ThreadingHTTPServer(("127.0.0.1", 0), Health) as service:
            thread = Thread(target=service.serve_forever, daemon=True)
            thread.start()
            try:
                url = f"http://127.0.0.1:{service.server_port}/health"
                opener = build_opener(ProxyHandler({}))

                def health():
                    try:
                        with opener.open(url, timeout=3) as result:
                            return result.status, json.load(result)["commit"]
                    except HTTPError as error:
                        with error:
                            return error.code, json.load(error)["commit"]

                if health() != (200, base):
                    raise RuntimeError("baseline failed before release")
                deploy(merged)
                status, served = health()
                if served != merged:
                    raise RuntimeError("service did not serve the merged artifact")
                if status == 200:
                    return {"result": "healthy", "merged": True, "deployed": True}
                deploy(base)
                if health() != (200, base):
                    raise RuntimeError("rollback could not be verified")
                return {"result": "rollback-verified", "merged": True, "deployed": True}
            finally:
                service.shutdown()
                thread.join(timeout=3)


if __name__ == "__main__":
    for options, expected in [
        ({}, "healthy"),
        ({"fail_health": True}, "rollback-verified"),
        ({"deny_review": True}, "review-held"),
    ]:
        result = run_pilot(**options)
        if result["result"] != expected:
            raise RuntimeError(f"unexpected result: {result}")
        print(json.dumps(result, sort_keys=True))
