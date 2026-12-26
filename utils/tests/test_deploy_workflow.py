"""Tests for the deploy script embedded in .github/workflows/deploy.yml.

The real script text is extracted from the workflow file and executed with
stub `df`, `git`, `docker`, `docker-compose`, `curl` and `sleep` commands on
PATH, so nothing real is contacted. Every scenario runs under BOTH shell
modes - plain `bash -c` (the real remote semantics: appleboy/ssh-action v1
removed script_stop and runs without set -e) and
`bash --noprofile --norc -eo pipefail -c` (GitHub's run-step flags) - because
the script itself sets `set -e` and must behave identically either way.

Stub behavior is driven by environment variables:

  FREE_KB          - value the df stub reports as available (default: plenty)
  BUILD_RC         - exit code of `docker-compose build` (default 0)
  DOWN_RC          - exit code of `docker-compose down` (default 0)
  UP_CODES         - comma-separated exit codes for `docker-compose up`;
                     the last value repeats (default "0")
  MIGRATE_RC       - exit code of `... manage.py migrate` (default 0)
  COLLECTSTATIC_RC - exit code of `... manage.py collectstatic` (default 0)
  COMPILEMESSAGES_RC - exit code of `... manage.py compilemessages` (default 0)
  RESTART_RC       - exit code of `docker-compose restart web` (default 0)
  CURL_CODES       - comma-separated http_code sequence for curl; the last
                     value repeats (default "200")
  WEB_CID          - when set, `docker-compose ps -q web` reports this id and
                     docker inspect returns the STUB_PREV_* values
  STUB_PREV_TAG / STUB_PREV_ID - image tag/id of the "running" container

Pure stdlib: also runs standalone with `python3 utils/tests/test_deploy_workflow.py`.
"""
import os
import stat
import subprocess
import tempfile
import textwrap
import unittest

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
WORKFLOW = os.path.join(REPO_ROOT, ".github", "workflows", "deploy.yml")

SHELL_MODES = {
    "plain bash (real appleboy/ssh-action semantics)": ["bash", "-c"],
    "bash -eo pipefail (GitHub run-step flags)": ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c"],
}


def extract_script(path):
    """Pull the `script: |` block out of the workflow YAML (indent-based)."""
    with open(path, encoding="utf-8") as fh:
        lines = fh.read().splitlines()
    for i, line in enumerate(lines):
        if line.strip().startswith("script: |"):
            base = len(line) - len(line.lstrip())
            body = []
            for cont in lines[i + 1:]:
                if cont.strip() == "":
                    body.append("")
                    continue
                indent = len(cont) - len(cont.lstrip())
                if indent <= base:
                    break
                body.append(cont[base + 2:])
            return "\n".join(body) + "\n"
    raise AssertionError("no script block found in deploy.yml")


def seq_stub(var, default, counter):
    """Shell fragment: consume comma-separated exit codes from $var."""
    return textwrap.dedent(f"""\
        N=$(cat "${counter}" 2>/dev/null || echo 0)
        N=$((N + 1))
        echo "$N" > "${counter}"
        C=$(echo "${{{var}:-{default}}}" | cut -d, -f"$N")
        [ -z "$C" ] && C=$(echo "${{{var}:-{default}}}" | awk -F, '{{print $NF}}')
    """)


STUBS = {
    "df": '#!/bin/sh\nif [ "$1" = "--output=avail" ]; then echo " Avail"; echo " ${FREE_KB:-99999999}"; fi\n',
    "git": '#!/bin/sh\necho "git $*" >> "$CALL_LOG"\n',
    "sleep": '#!/bin/sh\necho "sleep $1" >> "$CALL_LOG"\n',
    "docker-compose": textwrap.dedent("""\
        #!/bin/sh
        echo "docker-compose $*" >> "$CALL_LOG"
        if [ "$1" = "ps" ] && [ "$2" = "-q" ]; then
          [ -n "$WEB_CID" ] && echo "$WEB_CID"
          exit 0
        fi
        if [ "$1" = "build" ]; then exit "${BUILD_RC:-0}"; fi
        if [ "$1" = "down" ]; then exit "${DOWN_RC:-0}"; fi
        if [ "$1" = "restart" ]; then exit "${RESTART_RC:-0}"; fi
        if [ "$1" = "up" ]; then
        """) + seq_stub("UP_CODES", "0", "UP_N") + textwrap.dedent("""\
          exit "$C"
        fi
        if [ "$1" = "exec" ]; then
          case "$*" in
            *migrate*) exit "${MIGRATE_RC:-0}";;
            *collectstatic*) exit "${COLLECTSTATIC_RC:-0}";;
            *compilemessages*) exit "${COMPILEMESSAGES_RC:-0}";;
          esac
        fi
        exit 0
        """),
    "docker": textwrap.dedent(
        """\
        #!/bin/sh
        echo "docker $*" >> "$CALL_LOG"
        if [ "$1" = "inspect" ]; then
          case "$3" in
            *Config.Image*) echo "${STUB_PREV_TAG:-halalkorea_web:latest}";;
            *Image*) echo "${STUB_PREV_ID:-sha256:previmage}";;
          esac
          exit 0
        fi
        exit 0
        """
    ),
    "curl": "#!/bin/sh\necho \"curl $*\" >> \"$CALL_LOG\"\n" + seq_stub("CURL_CODES", "200", "CURL_N") + 'printf \'%s\' "$C"\n',
}


class DeployScriptTest(unittest.TestCase):
    maxDiff = None

    def run_script(self, env_extra=None, shell=None):
        tmp = tempfile.mkdtemp()
        bin_dir = os.path.join(tmp, "bin")
        os.makedirs(bin_dir)
        for name, content in STUBS.items():
            p = os.path.join(bin_dir, name)
            with open(p, "w") as f:
                f.write(content)
            os.chmod(p, os.stat(p).st_mode | stat.S_IEXEC)
        call_log = os.path.join(tmp, "calls.log")
        env = dict(os.environ)
        env.update({
            "PATH": bin_dir + ":" + env["PATH"],
            "CALL_LOG": call_log,
            "CURL_N": os.path.join(tmp, "curl_n"),
            "UP_N": os.path.join(tmp, "up_n"),
            "WEB_CID": "",
        })
        env.update(env_extra or {})
        argv = (shell or ["bash", "-c"]) + [extract_script(WORKFLOW).replace("/home/jmx/halal-korea", tmp)]
        proc = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=120)
        calls = ""
        if os.path.exists(call_log):
            with open(call_log) as fh:
                calls = fh.read()
        return proc, calls

    def run_both_shells(self, env_extra=None):
        """Run the scenario under both shell modes; outcomes must agree."""
        results = {}
        for label, shell in SHELL_MODES.items():
            results[label] = self.run_script(env_extra, shell)
        rcs = {label: r[0].returncode for label, r in results.items()}
        self.assertEqual(len(set(rcs.values())), 1,
                         "shell modes disagree on exit code: %r" % rcs)
        return next(iter(results.values()))

    def test_happy_path_builds_before_down_then_migrates(self):
        proc, calls = self.run_both_shells({"WEB_CID": "cid123"})
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        seq = [l for l in calls.splitlines() if l.startswith("docker-compose ")]
        self.assertEqual(
            [s.split()[1] for s in seq if s.split()[1] in ("build", "down", "up")],
            ["build", "down", "up"],
            "expected build BEFORE down before up: %r" % seq,
        )
        self.assertIn("Host: halal-korea.com", calls)
        self.assertIn("docker-compose exec -T web python manage.py migrate", calls)
        self.assertIn("collectstatic --noinput", calls)
        self.assertIn("compilemessages -l ko -l uz", calls)
        self.assertIn("docker-compose restart web", calls)
        order = [c for c in seq if "manage.py" in c or c.endswith("restart web")]
        self.assertEqual(
            [c.split("manage.py ")[-1].split()[0] if "manage.py" in c else "restart" for c in order],
            ["migrate", "collectstatic", "compilemessages", "restart"],
            "post-migration steps must keep their order: %r" % order,
        )
        self.assertNotIn("docker tag", calls, "healthy deploy must not roll back")

    def test_failed_build_never_takes_site_down(self):
        proc, calls = self.run_both_shells({"BUILD_RC": "1", "WEB_CID": "cid123"})
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("docker-compose build", calls)
        self.assertNotIn(
            "docker-compose down", calls,
            "down must not run when the build failed - that is what took the site down",
        )

    def test_low_disk_aborts_before_any_docker_command(self):
        proc, calls = self.run_both_shells({"FREE_KB": "1024", "WEB_CID": "cid123"})
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("Free space first", proc.stdout)
        self.assertNotIn("docker-compose", calls)
        self.assertNotIn("docker inspect", calls)

    def test_health_check_retries_then_migrates(self):
        proc, calls = self.run_both_shells({"CURL_CODES": "000,000,200", "WEB_CID": "cid123"})
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertIn("not healthy yet (attempt 1, status 000)", proc.stdout)
        self.assertIn("docker-compose exec -T web python manage.py migrate", calls)

    def test_unhealthy_http_statuses_fail_readiness(self):
        for code in ("400", "500", "503", "301"):
            with self.subTest(code=code):
                proc, calls = self.run_both_shells({"CURL_CODES": code})  # no WEB_CID: no rollback target
                self.assertNotEqual(proc.returncode, 0, "status %s must not pass" % code)
                self.assertNotIn("manage.py migrate", calls)
                self.assertIn("failed its health check", proc.stdout)

    def test_health_failure_rolls_back_to_previous_image(self):
        # 6 unhealthy answers for the new version, then healthy after rollback
        proc, calls = self.run_both_shells({
            "CURL_CODES": "000,000,000,000,000,000,200",
            "WEB_CID": "cid123",
        })
        self.assertNotEqual(proc.returncode, 0, "deploy itself must report failure")
        self.assertIn("docker tag sha256:previmage halalkorea_web:latest", calls)
        self.assertEqual(calls.count("docker-compose down"), 2)
        self.assertIn("Deploy FAILED, rollback succeeded", proc.stdout)
        self.assertNotIn("manage.py migrate", calls,
                         "migrations must not run before a failed health check")

    def test_health_failure_without_previous_image_just_fails(self):
        proc, calls = self.run_both_shells({"CURL_CODES": "500"})  # WEB_CID empty
        self.assertNotEqual(proc.returncode, 0)
        self.assertNotIn("docker tag", calls)
        self.assertIn("docker-compose logs web", calls)
        self.assertNotIn("manage.py migrate", calls)

    def test_up_failure_rolls_back(self):
        # First `up -d` fails (site down), rollback's `up -d` succeeds.
        proc, calls = self.run_both_shells({
            "UP_CODES": "1,0", "CURL_CODES": "200", "WEB_CID": "cid123",
        })
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("the site is DOWN", proc.stdout)
        self.assertIn("docker tag sha256:previmage halalkorea_web:latest", calls)
        self.assertIn("Deploy FAILED, rollback succeeded", proc.stdout)
        self.assertNotIn("manage.py migrate", calls)

    def test_up_failure_without_previous_image_just_fails(self):
        proc, calls = self.run_both_shells({"UP_CODES": "1"})  # no WEB_CID
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("the site is DOWN", proc.stdout)
        self.assertIn("nothing to roll back to", proc.stdout)
        self.assertNotIn("docker tag", calls)

    def test_down_failure_aborts_with_manual_check_message(self):
        proc, calls = self.run_both_shells({"DOWN_RC": "1", "WEB_CID": "cid123"})
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("down failed midway", proc.stdout)
        self.assertNotIn("docker-compose up", calls)
        self.assertNotIn("docker tag", calls)

    def test_migration_failure_is_reported_truthfully(self):
        proc, calls = self.run_both_shells({"MIGRATE_RC": "1", "WEB_CID": "cid123"})
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("MIGRATION FAILED", proc.stdout)
        self.assertIn("partially migrated", proc.stdout)
        self.assertNotIn("Deployment completed successfully", proc.stdout,
                         "a failed migration must never end in a success message")
        self.assertNotIn("collectstatic", calls)
        self.assertNotIn("docker tag", calls,
                         "no rollback after the database may have changed")

    def test_collectstatic_failure_is_reported_truthfully(self):
        proc, calls = self.run_both_shells({"COLLECTSTATIC_RC": "1", "WEB_CID": "cid123"})
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("COLLECTSTATIC FAILED", proc.stdout)
        self.assertNotIn("Deployment completed successfully", proc.stdout)
        self.assertNotIn("docker tag", calls)

    def test_compilemessages_failure_is_reported_truthfully(self):
        proc, calls = self.run_both_shells({"COMPILEMESSAGES_RC": "1", "WEB_CID": "cid123"})
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("COMPILEMESSAGES FAILED", proc.stdout)
        self.assertNotIn("Deployment completed successfully", proc.stdout)
        self.assertNotIn("docker-compose restart web", calls,
                         "a failed compile must not be followed by a success path")
        self.assertNotIn("docker tag", calls)

    def test_restart_failure_is_reported_truthfully(self):
        proc, calls = self.run_both_shells({"RESTART_RC": "1", "WEB_CID": "cid123"})
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("RESTART FAILED", proc.stdout)
        self.assertNotIn("Deployment completed successfully", proc.stdout)
        self.assertNotIn("docker tag", calls)


if __name__ == "__main__":
    unittest.main()
