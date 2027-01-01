"""Tests with real git repositories, real encryption and a simulated Supervisor."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import contextlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, os.environ.get("DEPLOY_PATH", str(Path(__file__).parent.parent / "data")))

import deploy  # noqa: E402  pylint: disable=wrong-import-position

FILES = {
    ".gitattributes": "/secrets.yaml filter=git-crypt diff=git-crypt\n",
    ".gitignore": "/custom_components/\n",
    "automations/one.yaml": "one: 1\n",
    "configuration.yaml": "default_config: null\n",
    "custom_components/hacs/__init__.py": "",
    "esphome/desk.yaml": "packages:\n  device: !include 'devices/desk.yaml'\n",
    "esphome/devices/desk.yaml": "packages:\n  common: !include '../packages/common.yaml'\n",
    "esphome/lamp.yaml": "logger: null\n",
    "esphome/packages/common.yaml": "logger: null\n",
    "esphome/secrets.yaml": "password: 1\n",
    "frigate.yaml": "a: 1\n",
    "lovelace/admin/dashboard.yaml": "views: []\n",
    "lovelace/admin/views/system.yaml": "title: 'System'\n",
    "packages/alarm.yaml": "recorder:\n  days: 1\n",
    "packages/lights.yaml": (
        "automation:\n  - alias: 'One'\n    code: !secret 'one'\nrecorder:\n  days: 1\n"
        "script:\n  one: {}\ntemplate: []\n"
    ),
    "scenes.yaml": "[]\n",
    "secrets.yaml": "password: 'one'\n",
    "ui-lovelace.yaml": "views: []\n",
    "zigbee2mqtt/.gitattributes": "/configuration.yaml filter=zigbee2mqtt\n",
    "zigbee2mqtt/configuration.yaml": "version: 5\nserial:\n  port: 'tcp://one'\n",
    "zigbee2mqtt/devices.yaml": "a: 1\n",
    "zigbee2mqtt/normalize_config.yq": (
        'del(.mqtt) | (.. | select(tag == "!!str")) style = "single"\n'
    ),
}

# The same settings as above, in the way that Zigbee2MQTT writes them.
REWRITTEN = "version: 5\nserial:\n  port: tcp://one\nmqtt:\n  password: hunter2\n"


def run(*args, cwd):
    """Run a command and return its output."""
    return subprocess.run(args, cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def write(root, files):
    """Write files, or delete those without any content."""
    for path, content in files.items():
        target = Path(root, path)
        if content is None:
            target.unlink()
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content)


class Supervisor(ThreadingHTTPServer):
    """A Supervisor that remembers what it was asked to do."""

    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.calls = []
        self.config = {"state": "RUNNING", "recovery_mode": False, "safe_mode": False}
        self.states = {deploy.ALARM: "armed_away", deploy.SET_ASIDE_SWITCH: "off"}
        self.services = {
            **{domain: ["reload", "turn_on"] for domain in (*deploy.RELOADABLE_DOMAINS, "group")},
            "recorder": ["purge"],
        }
        self.fail = {}
        self.hooks = {}

    def named(self, name):
        """Return the data of all requests to a path that ends with this name."""
        return [data for path, data in self.calls if path.endswith(name)]

    def reloaded(self):
        """Return the domains that were reloaded."""
        return [path.split("/")[-2] for path, _ in self.calls if path.endswith("/reload")]


class Handler(BaseHTTPRequestHandler):
    """Answers like the Supervisor and like Home Assistant."""

    def log_message(self, *args):  # pylint: disable=arguments-differ
        """Don't log requests."""

    def answer(self, status, data):
        """Send a response."""
        self.send_response(status)
        self.end_headers()
        self.wfile.write(json.dumps(data).encode())

    def do_GET(self):  # pylint: disable=invalid-name
        """Return a state, the configuration or the services."""
        entity_id = self.path.split("/")[-1]
        if self.path == "/core/api/config":
            self.answer(200, self.server.config)
        elif self.path == "/core/api/services":
            self.answer(
                200,
                [
                    {"domain": domain, "services": {service: {} for service in services}}
                    for domain, services in self.server.services.items()
                ],
            )
        elif self.server.states.get(entity_id) is None:
            self.answer(404, {"message": "Entity not found."})
        else:
            self.answer(200, {"state": self.server.states[entity_id]})

    def do_POST(self):  # pylint: disable=invalid-name
        """Remember the request."""
        data = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or "{}")
        self.server.calls.append((self.path, data))
        if hook := self.server.hooks.get(self.path):
            hook()
        failures = self.server.fail.get(self.path, 0)
        if failures:
            self.server.fail[self.path] = failures - 1
            self.answer(400, {"result": "error", "message": "\x1b[31mIt failed\x1b[0m\n\nHere"})
        else:
            self.answer(200, {"result": "ok"})


class DeployTest(unittest.TestCase):
    """Deploys from one repository into another."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        environment = mock.patch.dict(
            os.environ,
            {
                "GIT_CONFIG_GLOBAL": str(root / "gitconfig"),
                "GIT_CONFIG_NOSYSTEM": "1",
            },
        )
        environment.start()
        self.addCleanup(environment.stop)
        (root / "gitconfig").write_text(
            "[user]\nname = Test\nemail = test@localhost\n[init]\ndefaultBranch = master\n"
            "[advice]\ndetachedHead = false\n"
        )

        self.upstream = root / "upstream.git"
        self.author = root / "author"
        self.live = root / "live"
        run("git", "init", "--quiet", "--bare", str(self.upstream), cwd=root)
        run("git", "init", "--quiet", str(self.author), cwd=root)
        run("git", "remote", "add", "origin", str(self.upstream), cwd=self.author)
        run("git-crypt", "init", cwd=self.author)
        run("git-crypt", "export-key", str(root / "key"), cwd=self.author)
        self.old = self.commit(FILES)
        run("git", "clone", "--quiet", str(self.upstream), str(self.live), cwd=root)
        run("git-crypt", "unlock", str(root / "key"), cwd=self.live)
        for key, value in {
            "clean": "yq --from-file zigbee2mqtt/normalize_config.yq",
            "smudge": "cat",
            "required": "true",
        }.items():
            run("git", "config", f"filter.zigbee2mqtt.{key}", value, cwd=self.live)

        self.supervisor = Supervisor()
        threading.Thread(target=self.supervisor.serve_forever, args=(0.01,), daemon=True).start()
        self.addCleanup(self.supervisor.server_close)
        self.addCleanup(self.supervisor.shutdown)
        self.offer(self.old)

    def commit(self, files):
        """Push a commit and return its ID."""
        write(self.author, files)
        run("git", "add", "--all", "--force", cwd=self.author)
        run("git", "commit", "--quiet", "--message", "Change", cwd=self.author)
        run("git", "push", "--quiet", "origin", "master", cwd=self.author)
        return run("git", "rev-parse", "HEAD", cwd=self.author)

    def offer(self, commit):
        """Let Home Assistant offer a commit."""
        self.supervisor.states[deploy.TARGET_SENSOR] = commit
        return commit

    def deploy(self):
        """Run a deploy and return its exit code and notification."""
        settings = deploy.Settings(
            config=self.live,
            repository=str(self.upstream),
            supervisor=f"http://127.0.0.1:{self.supervisor.server_port}",
            token="token",
            poll_seconds=0.01,
            startup_seconds=0.5,
        )
        self.supervisor.calls.clear()
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = deploy.main(settings)
        self.log = re.sub(r"(?m)^\[\d\d:\d\d:\d\d\] ", "", output.getvalue())
        [notification] = self.supervisor.named("script/mobile_app_notify")
        self.assertEqual(self.supervisor.calls[0], ("/core/api/events/deploy_started", {}))
        self.assertEqual(
            self.supervisor.calls[-1],
            ("/core/api/events/deploy_finished", {"success": code == 0}),
        )
        return code, notification

    def head(self):
        """Return the commit that is checked out."""
        return run("git", "rev-parse", "HEAD", cwd=self.live)

    def read(self, path):
        """Return the content of a file."""
        return (self.live / path).read_text()

    def local_edits(self):
        """Return the output of `git status`."""
        return run("git", "status", "--porcelain", cwd=self.live)

    def assert_unchanged(self):
        """Make sure that everything is as it was before the deploy."""
        self.assertEqual(self.head(), self.old)
        for path, content in FILES.items():
            self.assertEqual(self.read(path), content, path)
        self.assertEqual(self.local_edits(), "")

    # What happens after a change

    def test_reload(self):
        new = self.offer(self.commit({"automations/one.yaml": "one: 2\n", "scenes.yaml": "[1]\n"}))
        code, notification = self.deploy()
        self.assertEqual(code, 0)
        self.assertEqual(self.head(), new)
        self.assertEqual(self.read("automations/one.yaml"), "one: 2\n")
        self.assertEqual(len(self.supervisor.named("automation/reload")), 1)
        self.assertEqual(len(self.supervisor.named("scene/reload")), 1)
        self.assertEqual(self.supervisor.named("/core/restart"), [])
        self.assertEqual(
            notification["message"], f"Deployed {new[:7]} and reloaded scenes and automations."
        )

    def edit_package(self, *replacements):
        """Push a commit that changes a package, and offer it."""
        text = FILES["packages/lights.yaml"]
        for old, new in replacements:
            self.assertIn(old, text)
            text = text.replace(old, new, 1)
        return self.offer(self.commit({"packages/lights.yaml": text}))

    def test_reload_package(self):
        new = self.edit_package(
            ("'One'", "'Two'"), ("one: {}", "two: {}"), ("template: []", "template: [{}]")
        )
        code, notification = self.deploy()
        self.assertEqual(code, 0)
        self.assertEqual(self.supervisor.reloaded(), ["template", "script", "automation"])
        self.assertEqual(self.supervisor.named("/core/restart"), [])
        self.assertEqual(
            notification["message"],
            f"Deployed {new[:7]} and reloaded template entities, scripts and automations.",
        )

    def test_reload_new_and_deleted_packages(self):
        self.offer(self.commit({"packages/new.yaml": "automation: []\n"}))
        self.assertEqual(self.deploy()[0], 0)
        self.assertEqual(self.supervisor.reloaded(), ["automation"])

        self.offer(self.commit({"packages/new.yaml": None, "packages/b.yaml": "script: {}\n"}))
        self.assertEqual(self.deploy()[0], 0)
        self.assertEqual(self.supervisor.reloaded(), ["script", "automation"])
        self.assertEqual(self.supervisor.named("/core/restart"), [])

    def test_restart_for_part_of_a_package(self):
        self.edit_package(("'One'", "'Two'"), ("days: 1", "days: 2"))
        self.assertEqual(self.deploy()[0], 0)
        self.assertEqual(self.supervisor.reloaded(), [])
        self.assertEqual(len(self.supervisor.named("/core/restart")), 1)
        self.assertIn("           packages/lights.yaml (recorder)\n", self.log)

    def test_restart_for_a_domain_that_is_not_used_yet(self):
        del self.supervisor.services["template"]
        self.edit_package(("template: []", "template: [{}]"))
        self.assertEqual(self.deploy()[0], 0)
        self.assertEqual(self.supervisor.reloaded(), [])
        self.assertEqual(len(self.supervisor.named("/core/restart")), 1)

    def test_restart_for_edits_that_were_set_aside(self):
        # Home Assistant may have loaded the edit to `recorder`, which isn't in either of the commits.
        edited = FILES["packages/lights.yaml"].replace("days: 1", "days: 9")
        write(self.live, {"packages/lights.yaml": edited})
        self.edit_package(("'One'", "'Two'"))
        self.supervisor.states[deploy.SET_ASIDE_SWITCH] = "on"
        self.assertEqual(self.deploy()[0], 0)
        self.assertEqual(len(self.supervisor.named("/core/restart")), 1)

    def test_failed_reload_of_package(self):
        self.edit_package(("'One'", "'Two'"), ("one: {}", "two: {}"))
        self.supervisor.fail["/core/api/services/automation/reload"] = 1
        code, notification = self.deploy()
        self.assertEqual(code, 1)
        self.assertEqual(self.supervisor.reloaded(), ["script", "automation"] * 2)
        self.assertIn("using the previous one", notification["message"])
        self.assert_unchanged()

    def test_changed_domains(self):
        for old, new, expected in (
            ("script: {}\n", "# Comment\nscript: {}  # Comment\n", set()),
            ("script: {a: 1}\n", "script: {a: true}\n", {"script"}),
            ("script: {a: 'b'}\n", "script: {a: !secret 'b'}\n", {"script"}),
            ("script: {a: !secret 'b'}\n", "script: {a: !secret 'c'}\n", {"script"}),
            ("script: !include 'a.yaml'\n", "script: !include 'b.yaml'\n", {"script"}),
            ("automation one: []\n", "automation one: [1]\n", {"automation"}),
            ("script: {}\n", "script: {}\nmqtt:\n", {"mqtt"}),
            ("script: {}\n", "", {"script"}),
            # An anchor can be used in another domain.
            ("script: &a [1]\nscene: *a\n", "script: &a [2]\nscene: *a\n", {"scene", "script"}),
            ("script: {}\n", "- script\n", None),
            ("script: {}\n", "script: [\n", None),
        ):
            with self.subTest(old=old, new=new):
                self.assertEqual(deploy.changed_domains(old, new), expected)

    def test_restart_with_changed_secret(self):
        new = self.offer(self.commit({"secrets.yaml": "password: 'two'\n"}))
        code, notification = self.deploy()
        self.assertEqual(code, 0)
        self.assertEqual(self.read("secrets.yaml"), "password: 'two'\n")
        self.assertEqual(len(self.supervisor.named("/core/check")), 1)
        self.assertEqual(len(self.supervisor.named("/core/restart")), 1)
        self.assertIn(f"Deployed {new[:7]} and restarted Home Assistant.", notification["message"])

    def test_follow_ups(self):
        self.offer(
            self.commit(
                {
                    "esphome/packages/common.yaml": "logger:\n  level: 'WARN'\n",
                    "frigate.yaml": "a: 2\n",
                    "zigbee2mqtt/devices.yaml": "a: 2\n",
                }
            )
        )
        code, notification = self.deploy()
        self.assertEqual(code, 0)
        self.assertEqual(self.supervisor.named("/core/restart"), [])
        self.assertEqual(
            notification["message"].splitlines()[1:],
            ["Flash with ESPHome: desk.", "Restart Zigbee2MQTT.", "Restart Frigate."],
        )

    def test_dashboard_is_loaded_again(self):
        for path in ("ui-lovelace.yaml", "lovelace/admin/dashboard.yaml"):
            os.utime(self.live / path, (1, 1))
        self.offer(self.commit({"lovelace/admin/views/system.yaml": "title: 'Other'\n"}))
        self.assertEqual(self.deploy()[0], 0)
        self.assertEqual(self.supervisor.named("/core/restart"), [])
        for path in ("ui-lovelace.yaml", "lovelace/admin/dashboard.yaml"):
            self.assertGreater((self.live / path).stat().st_mtime, 1)
        self.assertEqual(self.local_edits(), "")

    def test_classification(self):
        for paths, expected in {
            ("automations/a.yaml", "blueprints/automation/b.yaml"): (["automation"], []),
            ("blueprints/script/a.yaml",): (["script"], []),
            (".github/workflows/test.yaml", "apps/deploy/config.yaml", "www/a.svg"): ([], []),
            ("lovelace/admin/views/a.yaml", "ui-lovelace.yaml"): ([], []),
            ("lovelace/dashboards.yaml",): ([], ["lovelace/dashboards.yaml"]),
            ("automations/a.yaml", "packages/a.yaml"): (["automation"], ["packages/a.yaml"]),
            ("packages/a.txt",): ([], ["packages/a.txt"]),
            ("customize.yaml",): ([], ["customize.yaml"]),
            ("secrets.yaml",): ([], ["secrets.yaml"]),
            ("something/new.yaml",): ([], ["something/new.yaml"]),
        }.items():
            with self.subTest(paths=paths):
                self.assertEqual(deploy.sort_by_effect(paths), expected)

    def test_log(self):
        write(self.live, {"zigbee2mqtt/devices.yaml": "a: 'paired'\n"})
        new = self.offer(
            self.commit({"packages/alarm.yaml": "recorder:\n  days: 2\n", "scenes.yaml": None, "scripts.yaml": ""})
        )
        with mock.patch("deploy.seconds_since", return_value="1 s"):
            self.assertEqual(self.deploy()[0], 0)
        self.assertEqual(
            self.log,
            f"""\
Deploy dev
The alarm is armed_away
Home Assistant offers the commit {new[:7]}
Fetching master from {self.upstream}
Deploying {new[:7]} over {self.old[:7]}, with these commits:
           {new[:7]} Change
They add (A), modify (M) or delete (D) these files:
           M packages/alarm.yaml
           D scenes.yaml
           A scripts.yaml
Local edits that aren't affected:
           zigbee2mqtt/devices.yaml
No local edits are in the way
Updated the files. Checking the configuration, which can take a few minutes.
The configuration is valid (1 s)
The alarm is armed_away
Restarting Home Assistant, because these files can't be reloaded:
           packages/alarm.yaml (recorder)
Home Assistant: RUNNING (1 s)
Configuration Deployed:
           Deployed {new[:7]} and restarted Home Assistant.
           Local edits that were kept: zigbee2mqtt/devices.yaml.
Sent this as a notification to josh_phone
Finished after 1 s
""",
        )

    # Which commit is deployed

    def test_only_deploys_the_offered_commit(self):
        new = self.offer(self.commit({"scenes.yaml": "[1]\n"}))
        self.commit({"scenes.yaml": "[2]\n"})
        self.assertEqual(self.deploy()[0], 0)
        self.assertEqual(self.head(), new)

    def test_nothing_to_deploy(self):
        code, notification = self.deploy()
        self.assertEqual((code, notification["title"]), (0, "Nothing to Deploy"))
        self.assert_unchanged()

    def test_never_deploys_an_older_commit(self):
        new = self.commit({"scenes.yaml": "[1]\n"})
        run("git", "pull", "--quiet", cwd=self.live)
        code, notification = self.deploy()
        self.assertEqual((code, notification["title"]), (0, "Nothing to Deploy"))
        self.assertEqual(self.head(), new)

    def test_unusable_target(self):
        for target, message in {
            None: "It isn't known yet",
            "unavailable": "It isn't known yet",
            "0" * 40: "isn't on `master`",
        }.items():
            with self.subTest(target=target):
                self.offer(target)
                code, notification = self.deploy()
                self.assertEqual(code, 1)
                self.assertIn(message, notification["message"])
                self.assert_unchanged()

    # Problems with the checkout

    def test_local_commits(self):
        write(self.live, {"scenes.yaml": "[3]\n"})
        run("git", "commit", "--quiet", "--all", "--message", "Local", cwd=self.live)
        local = self.head()
        self.offer(self.commit({"automations/one.yaml": "one: 2\n"}))
        code, notification = self.deploy()
        self.assertEqual(code, 1)
        self.assertIn("local commits", notification["message"])
        self.assertEqual(self.head(), local)

    def test_unusable_checkout(self):
        self.offer(self.commit({"secrets.yaml": "password: 'two'\n"}))
        with mock.patch("deploy.shutil.which", return_value=None):
            self.assertIn("git-crypt isn't installed", self.deploy()[1]["message"])
        self.assert_unchanged()
        run("git", "switch", "--quiet", "--create", "other", cwd=self.live)
        self.assertIn("isn't checked out", self.deploy()[1]["message"])
        run("git", "switch", "--quiet", "master", cwd=self.live)
        self.assert_unchanged()
        key = self.live / ".git/git-crypt/keys/default"
        content = key.read_bytes()
        key.unlink()
        self.assertIn("locked", self.deploy()[1]["message"])
        key.write_bytes(content[:-20])
        self.assertEqual(self.deploy()[0], 1)
        key.write_bytes(content)
        self.assert_unchanged()

    def lock_with_another_key(self):
        """Push a secret that the live checkout can't decrypt."""
        shutil.rmtree(self.author / ".git/git-crypt")
        run("git-crypt", "init", cwd=self.author)
        self.offer(
            self.commit({"automations/one.yaml": "one: 2\n", "secrets.yaml": "password: 'two'\n"})
        )

    def test_secret_with_another_key(self):
        self.lock_with_another_key()
        code, notification = self.deploy()
        self.assertEqual(code, 1)
        self.assertEqual(notification["message"], "The new version of `secrets.yaml` can't be decrypted.")
        self.assert_unchanged()

    def test_git_stops_halfway(self):
        self.lock_with_another_key()
        with mock.patch("deploy.Repository.check_decryptable"):
            code, notification = self.deploy()
        self.assertEqual(code, 1)
        self.assertEqual(notification["message"], "`git merge` failed.")
        self.assert_unchanged()

    def test_refuses_to_delete_ignored_files(self):
        self.offer(
            self.commit(
                {
                    ".gitignore": "/custom_components/\n/frigate.yaml\n",
                    "custom_components/hacs/__init__.py": None,
                    "frigate.yaml": None,
                    "scenes.yaml": None,
                }
            )
        )
        code, notification = self.deploy()
        self.assertEqual(code, 1)
        self.assertIn(
            "should ignore: custom_components/hacs/__init__.py, frigate.yaml. Pull",
            notification["message"],
        )
        self.assert_unchanged()

    # Local edits

    def test_keeps_unrelated_local_edits(self):
        write(self.live, {"zigbee2mqtt/devices.yaml": "a: 'paired'\n"})
        self.offer(self.commit({"scenes.yaml": "[1]\n"}))
        code, notification = self.deploy()
        self.assertEqual(code, 0)
        self.assertEqual(self.read("zigbee2mqtt/devices.yaml"), "a: 'paired'\n")
        self.assertIn("kept: zigbee2mqtt/devices.yaml.", notification["message"])

    def test_ignores_files_that_zigbee2mqtt_only_rewrote(self):
        write(self.live, {"zigbee2mqtt/configuration.yaml": REWRITTEN})
        new = self.offer(self.commit({"scenes.yaml": "[1]\n"}))
        code, notification = self.deploy()
        self.assertEqual(code, 0)
        self.assertEqual(notification["message"], f"Deployed {new[:7]} and reloaded scenes.")
        self.assertEqual(self.read("zigbee2mqtt/configuration.yaml"), REWRITTEN)

    def test_replaces_files_that_zigbee2mqtt_only_rewrote(self):
        write(self.live, {"zigbee2mqtt/configuration.yaml": REWRITTEN})
        changed = "version: 5\nserial:\n  port: 'tcp://two'\n"
        new = self.offer(self.commit({"zigbee2mqtt/configuration.yaml": changed}))
        code, notification = self.deploy()
        self.assertEqual(code, 0)
        self.assertEqual(
            notification["message"], f"Deployed {new[:7]}.\nRestart Zigbee2MQTT."
        )
        self.assertEqual(self.read("zigbee2mqtt/configuration.yaml"), changed)

    def test_goes_back_after_zigbee2mqtt_rewrote_a_file(self):
        changed = "version: 5\nserial:\n  port: 'tcp://two'\n"
        self.offer(self.commit({"zigbee2mqtt/configuration.yaml": changed}))
        self.supervisor.hooks["/core/check"] = lambda: write(
            self.live, {"zigbee2mqtt/configuration.yaml": REWRITTEN.replace("one", "two")}
        )
        self.supervisor.fail["/core/check"] = 1
        self.assertEqual(self.deploy()[0], 1)
        self.assert_unchanged()
        self.assertNotIn("local/", run("git", "branch", cwd=self.live))

    def test_sets_edits_aside_without_the_password(self):
        # The app uses the filter even if it wasn't set up in the checkout.
        run("git", "config", "--remove-section", "filter.zigbee2mqtt", cwd=self.live)
        write(
            self.live,
            {"zigbee2mqtt/configuration.yaml": REWRITTEN.replace("version: 5", "version: 6")},
        )
        self.supervisor.states[deploy.SET_ASIDE_SWITCH] = "on"
        self.offer(self.commit({"zigbee2mqtt/configuration.yaml": "version: 7\n"}))
        code, _ = self.deploy()
        self.assertEqual(code, 0)
        self.assertEqual(self.read("zigbee2mqtt/configuration.yaml"), "version: 7\n")
        branch = run("git", "branch", "--list", "local/*", "--format=%(refname:short)", cwd=self.live)
        self.assertEqual(
            run("git", "cat-file", "blob", f"{branch}:zigbee2mqtt/configuration.yaml", cwd=self.live),
            "version: 6\nserial:\n  port: 'tcp://one'",
        )

    def test_stops_at_conflicting_local_edits(self):
        write(self.live, {"scenes.yaml": "[3]\n", "scripts.yaml": "untracked: 1\n"})
        self.offer(self.commit({"scenes.yaml": "[1]\n", "scripts.yaml": "{}\n"}))
        code, notification = self.deploy()
        self.assertEqual(code, 1)
        self.assertIn("edited locally: scenes.yaml, scripts.yaml.", notification["message"])
        self.assertEqual(notification["actions"][0]["action"], "DEPLOY_SET_ASIDE")
        self.assertEqual(self.head(), self.old)
        self.assertEqual(self.read("scenes.yaml"), "[3]\n")
        self.assertEqual(self.read("scripts.yaml"), "untracked: 1\n")

    def edit_conflicting_files(self):
        """Change, add and delete files locally that a commit changes too."""
        write(
            self.live,
            {
                "frigate.yaml": None,
                "scenes.yaml": "[3]\n",
                "scripts.yaml": "untracked: 1\n",
                "secrets.yaml": "password: 'local'\n",
                "zigbee2mqtt/devices.yaml": "a: 'paired'\n",
            },
        )
        self.supervisor.states[deploy.SET_ASIDE_SWITCH] = "on"
        return self.offer(
            self.commit(
                {
                    "frigate.yaml": "a: 2\n",
                    "scenes.yaml": "[1]\n",
                    "scripts.yaml": "{}\n",
                    "secrets.yaml": "password: 'two'\n",
                }
            )
        )

    def test_sets_conflicting_local_edits_aside(self):
        new = self.edit_conflicting_files()
        code, notification = self.deploy()
        self.assertEqual(code, 0)
        self.assertEqual(self.head(), new)
        self.assertEqual(len(self.supervisor.named("input_boolean/turn_off")), 1)
        for path, content in {
            "frigate.yaml": "a: 2\n",
            "scenes.yaml": "[1]\n",
            "scripts.yaml": "{}\n",
            "secrets.yaml": "password: 'two'\n",
            "zigbee2mqtt/devices.yaml": "a: 'paired'\n",
        }.items():
            self.assertEqual(self.read(path), content)
        self.assertEqual(self.local_edits(), "M zigbee2mqtt/devices.yaml")

        branch = run("git", "branch", "--list", "local/*", "--format=%(refname:short)", cwd=self.live)
        self.assertIn(f"`{branch}`", notification["message"])
        self.assertEqual(
            run("git", "diff", "--name-status", self.old, branch, cwd=self.live).split("\n"),
            ["D\tfrigate.yaml", "M\tscenes.yaml", "A\tscripts.yaml", "M\tsecrets.yaml"],
        )
        blob = subprocess.run(
            ["git", "cat-file", "blob", f"{branch}:secrets.yaml"],
            cwd=self.live, check=True, capture_output=True,
        ).stdout
        self.assertTrue(blob.startswith(b"\0GITCRYPT\0"))

    def test_brings_local_edits_back_after_a_failure(self):
        self.edit_conflicting_files()
        before = self.local_edits()
        self.supervisor.fail["/core/check"] = 1
        code, notification = self.deploy()
        self.assertEqual((code, notification["title"]), (1, "Deploy Failed"))
        self.assertEqual(self.head(), self.old)
        self.assertEqual(self.local_edits(), before)
        self.assertEqual(self.read("scenes.yaml"), "[3]\n")
        self.assertEqual(self.read("scripts.yaml"), "untracked: 1\n")
        self.assertEqual(self.read("secrets.yaml"), "password: 'local'\n")
        self.assertFalse((self.live / "frigate.yaml").exists())

    # Failures

    def test_invalid_configuration(self):
        self.offer(self.commit({"packages/alarm.yaml": "recorder:\n  days: 2\n", "scripts.yaml": "{}\n"}))
        self.supervisor.fail["/core/check"] = 1
        code, notification = self.deploy()
        self.assertEqual((code, notification["title"]), (1, "Deploy Failed"))
        self.assertEqual(self.supervisor.named("/core/restart"), [])
        self.assertRegex(
            self.log, r"The configuration isn't valid \(0 s\):\n +It failed\n +Here\n"
        )
        self.assertFalse((self.live / "scripts.yaml").exists())
        self.assert_unchanged()

    def test_file_written_during_the_check(self):
        self.offer(self.commit({"zigbee2mqtt/devices.yaml": "a: 2\n"}))
        self.supervisor.hooks["/core/check"] = lambda: write(
            self.live, {"zigbee2mqtt/devices.yaml": "a: 'paired'\n"}
        )
        self.supervisor.fail["/core/check"] = 1
        self.assertEqual(self.deploy()[0], 1)
        self.assert_unchanged()
        self.assertIn("local/", run("git", "branch", cwd=self.live))

    def test_recovery_mode(self):
        self.offer(self.commit({"packages/alarm.yaml": "recorder:\n  days: 2\n"}))

        def restart():
            broken = self.read("packages/alarm.yaml") == "recorder:\n  days: 2\n"
            self.supervisor.config["recovery_mode"] = broken

        self.supervisor.hooks["/core/restart"] = restart
        code, notification = self.deploy()
        self.assertEqual(code, 1)
        self.assertEqual(len(self.supervisor.named("/core/restart")), 2)
        self.assertIn("running the previous one again", notification["message"])
        self.assert_unchanged()

    def test_edit_after_going_back(self):
        self.offer(self.commit({"packages/alarm.yaml": "recorder:\n  days: 2\n", "scenes.yaml": "[1]\n"}))

        def restart():
            if self.head() == self.old:
                write(self.live, {"scenes.yaml": "[3]\n"})

        self.supervisor.hooks["/core/restart"] = restart
        self.supervisor.fail["/core/restart"] = 1
        self.assertEqual(self.deploy()[0], 1)
        self.assertEqual(self.read("scenes.yaml"), "[3]\n")

    def test_rejected_restart(self):
        self.offer(self.commit({"packages/alarm.yaml": "recorder:\n  days: 2\n"}))
        self.supervisor.fail["/core/restart"] = 1
        code, notification = self.deploy()
        self.assertEqual(code, 1)
        self.assertIn("running the previous one again", notification["message"])
        self.assert_unchanged()

    def test_slow_start(self):
        self.offer(self.commit({"packages/alarm.yaml": "recorder:\n  days: 2\n"}))
        self.supervisor.config["state"] = "STARTING"
        code, notification = self.deploy()
        self.assertEqual(code, 1)
        self.assertIn("previous one either", notification["message"])
        self.assert_unchanged()

    def test_failed_reload(self):
        self.offer(self.commit({"automations/one.yaml": "one: 2\n"}))
        self.supervisor.fail["/core/api/services/automation/reload"] = 1
        code, notification = self.deploy()
        self.assertEqual(code, 1)
        self.assertEqual(len(self.supervisor.named("automation/reload")), 2)
        self.assertIn("using the previous one", notification["message"])
        self.assert_unchanged()

    def test_busy_alarm(self):
        self.offer(self.commit({"packages/alarm.yaml": "recorder:\n  days: 2\n"}))
        for state in deploy.ALARM_BUSY:
            with self.subTest(state=state):
                self.supervisor.states[deploy.ALARM] = state
                code, notification = self.deploy()
                self.assertEqual(code, 1)
                self.assertIn(f"The alarm is {state}.", notification["message"])
                self.assertEqual(self.supervisor.named("/core/check"), [])
                self.assert_unchanged()

    def test_alarm_goes_off_during_the_check(self):
        self.offer(self.commit({"packages/alarm.yaml": "recorder:\n  days: 2\n"}))
        self.supervisor.hooks["/core/check"] = lambda: self.supervisor.states.update(
            {deploy.ALARM: "triggered"}
        )
        code, _ = self.deploy()
        self.assertEqual(code, 1)
        self.assertEqual(self.supervisor.named("/core/restart"), [])
        self.assert_unchanged()


if __name__ == "__main__":
    unittest.main()
