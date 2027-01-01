"""Deploy the configuration from GitHub, and go back to the previous version if that fails.

See `DOCS.md` for what it does and when it stops.
"""

from dataclasses import dataclass
from datetime import datetime
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

import yaml

ALARM = "alarm_control_panel.alarm"
ALARM_BUSY = ("arming", "pending", "triggered")
APP = "92c48514_deploy"
BRANCH = "master"
FINISHED_EVENT = "deploy_finished"
NOTIFY_TARGET = "josh_phone"
REPOSITORY = "https://github.com/joshuaspence/home-assistant-config.git"
SET_ASIDE_ACTION = "DEPLOY_SET_ASIDE"
SET_ASIDE_SWITCH = "input_boolean.deploy_set_aside"
STARTED_EVENT = "deploy_started"
TARGET_SENSOR = "sensor.configuration_tested_commit"

# Files that Home Assistant can load again without a restart, with the domain to reload.
RELOADABLE = (
    ("automations/", "automation"),
    ("automations.yaml", "automation"),
    ("blueprints/automation/", "automation"),
    ("blueprints/script/", "script"),
    ("scenes.yaml", "scene"),
    ("scripts.yaml", "script"),
)

# The parts of a package that Home Assistant can load again without a restart, in this order, with their names for the
# notification. Automations come last, so new ones don't react to the entities that are added before them.
#
# Don't add `group`. That also removes and adds all groups of lights, locks and smoke detectors, and automations react
# to those.
RELOADABLE_DOMAINS = {
    "input_boolean": "input booleans",
    "rest_command": "REST commands",
    "command_line": "command line entities",
    "template": "template entities",
    "script": "scripts",
    "scene": "scenes",
    "automation": "automations",
}

# Dashboards are registered in this file, which is only read during startup.
DASHBOARDS = "lovelace/dashboards.yaml"

# Files that Home Assistant doesn't load during startup.
UNUSED = (
    ".",
    "apps/",
    "esphome/",
    "frigate.yaml",
    "lovelace/",
    "repository.yaml",
    "ui-lovelace.yaml",
    "www/",
    "zigbee2mqtt/",
)


class DeployError(Exception):
    """Something that the user has to know about. Nothing was changed, or it was changed back."""

    def __init__(self, message, title="Deploy Stopped", actions=None):
        super().__init__(message)
        self.title = title
        self.actions = actions


@dataclass
class Settings:
    """Everything that the tests need to change."""

    config: Path = Path("/homeassistant")
    repository: str = REPOSITORY
    supervisor: str = "http://supervisor"
    token: str = ""
    poll_seconds: float = 5
    startup_seconds: float = 600


def log(message, details=()):
    """Write a message to the log of the app, with a line below it for each of the details."""
    print(f"[{datetime.now():%H:%M:%S}] {message}", flush=True)
    for detail in details:
        print(f"{'':11}{detail}", flush=True)


def seconds_since(start):
    """Return how long something took."""
    return f"{time.monotonic() - start:.0f} s"


def error_lines(error):
    """Return the lines of an error message of the Supervisor, without its colors."""
    body = error.read().decode(errors="replace")
    try:
        body = json.loads(body)["message"]
    except (KeyError, TypeError, ValueError):
        pass
    text = re.sub(r"\x1b\[[0-9;]*m", "", body or str(error))
    return [line for line in text.splitlines() if line.strip()]


class PackageLoader(yaml.SafeLoader):  # pylint: disable=too-many-ancestors
    """Loads YAML, but keeps tags such as `!secret` and `!include` instead of following them."""

    def construct_tagged(self, suffix, node):
        """Return the name of the tag together with its value."""
        if isinstance(node, yaml.MappingNode):
            return suffix, self.construct_mapping(node, deep=True)
        if isinstance(node, yaml.SequenceNode):
            return suffix, self.construct_sequence(node, deep=True)
        return suffix, self.construct_scalar(node)


PackageLoader.add_multi_constructor("!", PackageLoader.construct_tagged)


def package_domains(text):
    """Return the configuration of each domain in a package, in a form that can be compared."""
    package = yaml.load(text, PackageLoader) or {}  # noqa: S506
    if not isinstance(package, dict):
        raise ValueError("This isn't a package.")
    domains = {}
    for key, value in package.items():
        # A domain can occur more than once, such as `automation` and `automation lights`.
        # Unlike the values, their representations differ for `1` and `true`.
        domains.setdefault(str(key).split(" ")[0], []).append(repr((key, value)))
    return domains


def changed_domains(old, new):
    """Return the domains that differ between two versions of a package, or `None` if that isn't clear."""
    try:
        old, new = package_domains(old), package_domains(new)
    except (ValueError, yaml.YAMLError):
        return None
    return {domain for domain in old.keys() | new.keys() if old.get(domain) != new.get(domain)}


class Api:
    """The Supervisor, which also passes requests on to Home Assistant."""

    def __init__(self, settings):
        self.settings = settings

    def request(self, method, path, data=None, timeout=60):
        """Send a request and return the decoded response."""
        request = urllib.request.Request(
            self.settings.supervisor + path,
            method=method,
            data=None if data is None else json.dumps(data).encode(),
            headers={
                "Authorization": f"Bearer {self.settings.token}",
                "Content-Type": "application/json",
            },
        )
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read()
        return json.loads(body) if body else None

    def state(self, entity_id):
        """Return the state of an entity, or `None` if it doesn't exist."""
        try:
            return self.request("GET", f"/core/api/states/{entity_id}")["state"]
        except urllib.error.HTTPError as error:
            if error.code == 404:
                return None
            raise

    def action(self, name, data=None):
        """Perform an action in Home Assistant."""
        self.request("POST", f"/core/api/services/{name.replace('.', '/')}", data or {})

    def event(self, name, data=None):
        """Fire an event in Home Assistant."""
        self.request("POST", f"/core/api/events/{name}", data or {})

    def reloadable_domains(self):
        """Return the domains that can be reloaded. A domain that isn't used yet can't."""
        return {
            item["domain"]
            for item in self.request("GET", "/core/api/services")
            if "reload" in item["services"]
        } & RELOADABLE_DOMAINS.keys()

    def config_error(self):
        """Check the configuration and return what's wrong with it, which is nothing if it's valid."""
        try:
            self.request("POST", "/core/check", timeout=600)
        except urllib.error.HTTPError as error:
            return error_lines(error)
        return []

    def restart(self):
        """Restart Home Assistant and return whether it's running normally again."""
        start = time.monotonic()
        deadline = start + self.settings.startup_seconds
        state = None
        try:
            # The Supervisor answers once Home Assistant has started.
            self.request("POST", "/core/restart", timeout=self.settings.startup_seconds)
        except urllib.error.HTTPError as error:
            log("The restart failed:", error_lines(error))
            return False
        except OSError as error:
            log(f"No answer from the Supervisor: {error}")

        while time.monotonic() < deadline:
            try:
                config = self.request("GET", "/core/api/config", timeout=10)
            except (OSError, ValueError):
                config = {}
            if config.get("recovery_mode") or config.get("safe_mode"):
                log(f"Home Assistant started in recovery mode or safe mode ({seconds_since(start)})")
                return False
            if config.get("state") != state:
                state = config.get("state")
                log(f"Home Assistant: {state or 'not reachable'} ({seconds_since(start)})")
            if state == "RUNNING":
                return True
            time.sleep(self.settings.poll_seconds)
        log("Home Assistant took too long to start")
        return False


class Repository:
    """The checkout that Home Assistant runs from."""

    def __init__(self, path):
        self.path = Path(path)

    def git(self, *args, env=None, stdin=None, check=True):
        """Run git and return its output."""
        result = subprocess.run(
            [
                "git",
                "-c", "core.quotePath=false",
                "-c", "gc.auto=0",
                "-c", f"safe.directory={self.path}",
                # The checkout may not have been set up for these, or with programs at another path.
                "-c", "filter.git-crypt.clean=git-crypt clean",
                "-c", "filter.git-crypt.smudge=git-crypt smudge",
                "-c", "filter.git-crypt.required=true",
                "-c", "filter.zigbee2mqtt.clean=yq --from-file zigbee2mqtt/normalize_config.yq",
                "-c", "filter.zigbee2mqtt.smudge=cat",
                "-c", "filter.zigbee2mqtt.required=true",
                *args,
            ],
            cwd=self.path,
            env={
                **os.environ,
                "GIT_AUTHOR_NAME": "Home Assistant",
                "GIT_AUTHOR_EMAIL": "homeassistant@localhost",
                "GIT_COMMITTER_NAME": "Home Assistant",
                "GIT_COMMITTER_EMAIL": "homeassistant@localhost",
                "GIT_TERMINAL_PROMPT": "0",
                **(env or {}),
            },
            input=stdin,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        if check and result.returncode:
            error = result.stderr.decode(errors="replace").strip()
            log(f"git {args[0]} failed:", error.splitlines())
            raise DeployError(f"`git {args[0]}` failed.", title="Deploy Failed")
        return result

    def output(self, *args, **kwargs):
        """Run git and return its output as text."""
        return self.git(*args, **kwargs).stdout.decode().strip()

    def paths(self, *args, **kwargs):
        """Run git and return the paths in its output, which has to be separated by NULs."""
        return [path for path in self.git(*args, **kwargs).stdout.decode().split("\0") if path]

    def content(self, commit, path):
        """Return the decrypted content of a file in a commit, which is empty if it doesn't exist."""
        return self.git("cat-file", "--filters", f"{commit}:{path}", check=False).stdout

    def contains(self, commit, other):
        """Return whether `other` is part of the history of `commit`."""
        return self.git("merge-base", "--is-ancestor", other, commit, check=False).returncode == 0

    def check_usable(self):
        """Make sure that git can change the files before it starts to."""
        if not shutil.which("git-crypt"):
            raise DeployError("git-crypt isn't installed, so the secrets can't be decrypted.")
        if not (self.path / ".git").is_dir():
            raise DeployError("The configuration isn't a git checkout.")
        if not (self.path / ".git/git-crypt/keys/default").is_file():
            raise DeployError("The secrets are locked. Run `git-crypt unlock` first.")
        branch = self.output("symbolic-ref", "--short", "--quiet", "HEAD", check=False)
        if branch != BRANCH:
            raise DeployError(f"The branch `{BRANCH}` isn't checked out.")

    def check_decryptable(self, commit, paths):
        """Make sure that git can write the new version of these files.

        If git can't decrypt a file, it stops halfway and leaves the checkout incomplete.
        """
        for path in self.paths("ls-tree", "-r", "-z", "--name-only", commit, "--", *paths):
            if self.git("cat-file", "--filters", f"{commit}:{path}", check=False).returncode:
                raise DeployError(f"The new version of `{path}` can't be decrypted.")

    def edited(self):
        """Return the tracked files that were changed since the last commit."""
        return set(self.paths("diff", "--name-only", "--no-renames", "-z", "HEAD"))

    def refresh(self, paths):
        """Let git notice which of these files are still the same as in the last commit.

        If a filter removes all differences, git still refuses to replace the file because its size
        is different. Adding it doesn't stage anything, but makes git remember the new size.
        """
        if not paths:
            return
        touched = set(self.paths("diff-files", "--name-only", "-z", "--", *paths))
        if same := touched - self.edited():
            self.git("add", "--", *sorted(same))

    def untracked(self, paths):
        """Return which of these files exist without being tracked."""
        tracked = set(self.paths("ls-files", "-z"))
        return {
            path for path in paths if path not in tracked and os.path.lexists(self.path / path)
        }

    def ignored(self, commit, paths):
        """Return which of these files are ignored by the `.gitignore` files in a commit."""
        if not paths:
            return []
        with tempfile.TemporaryDirectory() as directory:
            for path in self.paths("ls-tree", "-r", "-z", "--name-only", commit):
                if path.split("/")[-1] == ".gitignore":
                    target = Path(directory, path)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(self.git("cat-file", "blob", f"{commit}:{path}").stdout)
            return self.paths(
                f"--git-dir={self.path / '.git'}",
                f"--work-tree={directory}",
                "-C", directory,
                "check-ignore", "--no-index", "-z", "--stdin",
                stdin="\0".join(paths).encode(),
                check=False,
            )

    def set_aside(self, paths):
        """Move local edits to a branch of their own and return its name."""
        branch = f"local/{datetime.now():%Y-%m-%d-%H%M%S}"
        paths = sorted(paths)
        with tempfile.TemporaryDirectory() as directory:
            env = {"GIT_INDEX_FILE": f"{directory}/index"}
            self.git("read-tree", "HEAD", env=env)
            self.git("add", "--all", "--force", "--", *paths, env=env)
            tree = self.output("write-tree", env=env)
        commit = self.output("commit-tree", tree, "-p", "HEAD", "-m", "Local edits")
        self.git("branch", branch, commit)
        self.restore("HEAD", paths)
        log(f"Moved these local edits to the branch {branch}:", paths)
        return branch

    def restore(self, commit, paths):
        """Make these files the same as in a commit, including files that don't exist in it."""
        existing = self.paths("ls-tree", "-r", "-z", "--name-only", commit, "--", *paths)
        if existing:
            self.git("restore", f"--source={commit}", "--worktree", "--", *existing)
        for path in set(paths) - set(existing):
            (self.path / path).unlink(missing_ok=True)
        # Don't leave anything staged.
        self.git("reset", "--quiet", "--", *paths)


def matches(path, prefixes):
    """Return whether a path is one of these files or in one of these folders."""
    return any(
        path.startswith(prefix) if prefix.endswith(("/", ".")) else path == prefix
        for prefix in prefixes
    )


def sort_by_effect(paths, packages=None, reloadable=frozenset(RELOADABLE_DOMAINS)):
    """Return which domains to reload for these files, and which files need a restart instead.

    `packages` has the changed domains of the packages, or `None` for those where that isn't clear.
    """
    packages = packages or {}
    domains = set()
    restart = []
    for path in paths:
        domain = next((domain for prefix, domain in RELOADABLE if matches(path, [prefix])), None)
        if domain:
            domains.add(domain)
        elif (changed := packages.get(path)) is not None:
            domains |= changed & reloadable
            if others := changed - reloadable:
                restart.append(f"{path} ({', '.join(sorted(others))})")
        elif path == DASHBOARDS or not matches(path, UNUSED):
            restart.append(path)
    return [domain for domain in RELOADABLE_DOMAINS if domain in domains], restart


def esphome_devices(config, paths):
    """Return the ESPHome devices whose configuration uses any of these files."""

    def files(path, seen):
        if path in seen or not path.is_file():
            return seen
        seen.add(path)
        if path.name != "secrets.yaml":
            text = path.read_text(encoding="utf-8", errors="replace")
            for include in re.findall(r"!include\s+(?:\{\s*file:\s*)?['\"]?([^'\"\s,}]+)", text):
                files(Path(os.path.normpath(path.parent / include)), seen)
        return seen

    changed = {config / path for path in paths}
    return [
        device.stem
        for device in sorted((config / "esphome").glob("*.yaml"))
        if device.name != "secrets.yaml" and files(device, set()) & changed
    ]


def follow_ups(config, paths):
    """Return what the user still has to do by hand."""
    result = []
    if devices := esphome_devices(config, paths):
        result.append(f"Flash with ESPHome: {', '.join(devices)}.")
    if "esphome/secrets.yaml" in paths:
        result.append("Flash the ESPHome devices that use the changed secrets.")
    if any(re.fullmatch(r"zigbee2mqtt/[^.].*\.(js|mjs|yaml)", path) for path in paths):
        result.append("Restart Zigbee2MQTT.")
    if "frigate.yaml" in paths:
        result.append("Restart Frigate.")
    return result


def enumeration(items):
    """Return a list as text, such as `a, b and c`."""
    return " and ".join(filter(None, [", ".join(items[:-1]), *items[-1:]]))


def listing(paths, limit=5):
    """Return a short list of files."""
    paths = sorted(paths)
    more = f" and {len(paths) - limit} more" if len(paths) > limit else ""
    return ", ".join(paths[:limit]) + more


class Deploy:
    """A single deploy."""

    def __init__(self, settings):
        self.settings = settings
        self.api = Api(settings)
        self.repository = Repository(settings.config)
        self.old = None
        self.changed = []
        self.rolled_back = False
        self.set_aside = None
        self.set_aside_paths = set()

    def check_alarm(self):
        """Don't restart at a moment when the alarm is doing something."""
        state = self.api.state(ALARM)
        log(f"The alarm is {state or 'not set up'}")
        if state in ALARM_BUSY:
            raise DeployError(f"The alarm is {state}. Try again once it's done.")

    def take_set_aside_request(self):
        """Return whether local edits may be set aside. This only counts for a single deploy."""
        requested = self.api.state(SET_ASIDE_SWITCH) == "on"
        if requested:
            log("Local edits may be set aside this time")
            self.api.action("input_boolean.turn_off", {"entity_id": SET_ASIDE_SWITCH})
        return requested

    def fetch_target(self):
        """Fetch the commit that Home Assistant offers and return its ID."""
        target = self.api.state(TARGET_SENSOR)
        if not re.fullmatch(r"[0-9a-f]{40}", target or ""):
            log(f"{TARGET_SENSOR} is {target}")
            raise DeployError("It isn't known yet which commit to deploy.")
        log(f"Home Assistant offers the commit {target[:7]}")
        tracking = f"refs/remotes/origin/{BRANCH}"
        log(f"Fetching {BRANCH} from {self.settings.repository}")
        self.repository.git(
            "fetch", "--no-tags", self.settings.repository, f"+refs/heads/{BRANCH}:{tracking}"
        )
        if not self.repository.contains(tracking, target):
            raise DeployError(f"The commit {target[:7]} isn't on `{BRANCH}`.")
        return target

    def handle_conflicts(self, target, may_set_aside):
        """Stop if the deploy would change files that were also edited locally."""
        edited = self.repository.edited()
        conflicts = edited & set(self.changed) | self.repository.untracked(self.changed)
        if others := edited - conflicts:
            log("Local edits that aren't affected:", sorted(others))
        if not conflicts:
            log("No local edits are in the way")
            return
        log("Local edits that are in the way:", sorted(conflicts))
        if not may_set_aside:
            raise DeployError(
                f"These files were edited locally: {listing(conflicts)}.",
                actions=[{"action": SET_ASIDE_ACTION, "title": "Set aside and deploy"}],
            )
        self.set_aside_paths = conflicts
        self.set_aside = self.repository.set_aside(conflicts)

    def roll_back(self):
        """Go back to the files from before the deploy, including local edits."""
        if self.rolled_back:
            return
        self.rolled_back = True
        log(f"Going back to {self.old[:7]}")
        if self.repository.output("rev-parse", "HEAD") != self.old:
            # Something may have written to these files in the meantime.
            if edits := self.repository.edited() & set(self.changed):
                self.repository.set_aside(edits)
            self.repository.refresh(self.changed)
            self.repository.git("reset", "--quiet", "--keep", self.old)
        else:
            # Git may have stopped after it had already changed some of the files.
            self.repository.restore(self.old, self.changed)
        if self.set_aside:
            self.repository.restore(self.set_aside, self.set_aside_paths)

    def changed_packages(self):
        """Return the changed domains of each package that changed."""
        result = {}
        for path in self.changed:
            if re.fullmatch(r"packages/.+\.yaml", path):
                # Home Assistant may have loaded the local edits that were set aside.
                old = self.set_aside if path in self.set_aside_paths else self.old
                result[path] = changed_domains(
                    self.repository.content(old, path), self.repository.content("HEAD", path)
                )
        return result

    def reload(self, domains):
        """Load the files of these domains again."""
        for domain in domains:
            log(f"Reloading: {domain}")
            self.api.action(f"{domain}.reload")

    def apply(self):
        """Make Home Assistant use the new files and return what was done."""
        domains, restart = sort_by_effect(
            self.changed, self.changed_packages(), self.api.reloadable_domains()
        )
        if restart:
            self.check_alarm()
            log("Restarting Home Assistant, because these files can't be reloaded:", restart)
            if not self.api.restart():
                self.roll_back()
                log("Restarting Home Assistant again with the previous version")
                running = self.api.restart()
                raise DeployError(
                    "Home Assistant didn't start properly with the new configuration. "
                    + (
                        "It's running the previous one again."
                        if running
                        else "It doesn't start properly with the previous one either."
                    ),
                    title="Deploy Failed",
                )
            return "restarted Home Assistant"

        try:
            self.reload(domains)
        except OSError as error:
            log(f"The reload failed: {error}")
            self.roll_back()
            self.reload(domains)
            raise DeployError(
                "Home Assistant couldn't load the new configuration. It's using the previous one.",
                title="Deploy Failed",
            ) from error

        if any(matches(path, ["lovelace/", "ui-lovelace.yaml"]) for path in self.changed):
            log("Dashboards changed. Reload the page to see that.")
            # Home Assistant only loads a dashboard again if its main file has changed.
            for path in (
                self.settings.config / "ui-lovelace.yaml",
                *self.settings.config.glob("lovelace/*/dashboard.yaml"),
            ):
                if path.is_file():
                    path.touch()
        if not domains:
            log("Home Assistant doesn't need a reload or a restart for these files")
            return None
        return f"reloaded {enumeration([RELOADABLE_DOMAINS[domain] for domain in domains])}"

    def run(self):
        """Deploy and return the title and the message of the notification."""
        may_set_aside = self.take_set_aside_request()
        self.repository.check_usable()
        self.check_alarm()
        target = self.fetch_target()

        self.old = self.repository.output("rev-parse", "HEAD")
        if self.repository.contains(self.old, target):
            return "Nothing to Deploy", f"{target[:7]} is already deployed."
        if not self.repository.contains(target, self.old):
            raise DeployError(f"There are local commits that aren't on `{BRANCH}`.")

        self.changed = self.repository.paths(
            "diff", "--name-only", "--no-renames", "-z", self.old, target
        )
        log(
            f"Deploying {target[:7]} over {self.old[:7]}, with these commits:",
            self.repository.output(
                "log", "--format=%h %s", "--abbrev=7", f"{self.old}..{target}"
            ).splitlines(),
        )
        log(
            "They add (A), modify (M) or delete (D) these files:",
            self.repository.output(
                "diff", "--name-status", "--no-renames", self.old, target
            ).replace("\t", " ").splitlines(),
        )

        deleted = self.repository.paths(
            "diff", "--name-only", "--no-renames", "--diff-filter=D", "-z", self.old, target
        )
        if ignored := self.repository.ignored(target, deleted):
            raise DeployError(
                f"This would delete files that git should ignore: {listing(ignored)}. "
                "Pull this commit by hand."
            )
        self.repository.check_decryptable(target, self.changed)
        self.handle_conflicts(target, may_set_aside)

        try:
            self.repository.refresh(self.changed)
            self.repository.git("merge", "--quiet", "--ff-only", target)
            log("Updated the files. Checking the configuration, which can take a few minutes.")
            start = time.monotonic()
            if error := self.api.config_error():
                log(f"The configuration isn't valid ({seconds_since(start)}):", error)
                raise DeployError(
                    "The new configuration isn't valid. Nothing was changed.",
                    title="Deploy Failed",
                )
            log(f"The configuration is valid ({seconds_since(start)})")
            done = self.apply()
        except BaseException:
            self.roll_back()
            raise

        message = [f"Deployed {target[:7]}{f' and {done}' if done else ''}."]
        message += follow_ups(self.settings.config, self.changed)
        if self.set_aside:
            message.append(f"Set aside in the branch `{self.set_aside}`: {listing(self.set_aside_paths)}.")
        if edited := self.repository.edited():
            message.append(f"Local edits that were kept: {listing(edited)}.")
        return "Configuration Deployed", "\n".join(message)

    def report(self, method, *args):
        """Tell Home Assistant something, but go on if it can't be reached."""
        try:
            method(*args)
        except (OSError, ValueError) as error:
            log(f"Couldn't report to Home Assistant: {error}")

    def notify(self, title, message, actions):
        """Send the result to the phone."""
        data = {
            "target": NOTIFY_TARGET,
            "title": title,
            "message": message,
            "tag": "deploy",
            "url": f"/config/app/{APP}/logs",
        }
        if actions:
            data["actions"] = actions
        self.api.action("script.mobile_app_notify", data)
        log(f"Sent this as a notification to {NOTIFY_TARGET}")


def main(settings):
    """Deploy, report the result and return the exit code."""
    start = time.monotonic()
    log(f"Deploy {os.environ.get('DEPLOY_VERSION', 'dev')}")
    deploy = Deploy(settings)
    actions = None
    success = False
    deploy.report(deploy.api.event, STARTED_EVENT)
    try:
        title, message = deploy.run()
        success = True
    except DeployError as error:
        title, message, actions = error.title, str(error), error.actions
    except Exception as error:  # pylint: disable=broad-except
        log(f"{type(error).__name__}: {error}")
        title, message = "Deploy Failed", "Something unexpected went wrong. See the log."

    log(f"{title}:", message.splitlines())
    deploy.report(deploy.notify, title, message, actions)
    deploy.report(deploy.api.event, FINISHED_EVENT, {"success": success})
    log(f"Finished after {seconds_since(start)}")
    return 0 if success else 1


if __name__ == "__main__":
    # Go back to the old files if the app is stopped halfway, such as when the host restarts.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(1))
    sys.exit(main(Settings(token=os.environ["SUPERVISOR_TOKEN"])))
