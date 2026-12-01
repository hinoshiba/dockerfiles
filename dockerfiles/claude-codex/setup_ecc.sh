#!/bin/bash
# Native Claude plugin bootstrap. The caller may warn and continue on failure.
set -eu

case "${SKILLS_BOOTSTRAP:-1}" in 0|no|NO|false|FALSE|off|OFF) exit 0 ;; esac
case "${ECC_BOOTSTRAP:-1}" in 0|no|NO|false|FALSE|off|OFF) exit 0 ;; esac
export PATH="${HOME}/.local/bin:${PATH}"

exec python3 - <<'PY'
import contextlib
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time


# v2.2.3 was released on 2026-10-01, beyond the image's 14-day cooldown.
# Review the executable hooks again before changing this immutable source.
REVISION = "c05b2d6614f62f6db0047669aa4eefb223d478f9"
VERSION = "2.2.3"
MARKETPLACE = "dockerfiles-ecc"
PLUGIN = "ecc@" + MARKETPLACE
EXISTING_IDS = {"ecc@ecc", "everything-claude-code@everything-claude-code"}
STAMP = "v2:" + REVISION
PACKAGE_HASH = "d658518a714b2834340704ca0d7eeb383fe1f061a00e66f001f58915a3de7c19"
LOCK_HASH = "c5a1610655ada847c7aa7e3e1eff287146babed59a67462b72a02b93ad8a8fe8"
MANIFESTS = {"package.json": PACKAGE_HASH, "package-lock.json": LOCK_HASH}
SEED = Path("/run/dockerfiles-ai-plugins/ecc.git")
CONFIG = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
PLUGINS_ROOT = Path(os.environ.get("CLAUDE_CODE_PLUGIN_CACHE_DIR") or CONFIG / "plugins")
STATE = CONFIG / "dockerfiles-ecc"
MARKER = STATE / "bootstrapped"
REFRESH = os.environ.get("SKILLS_REFRESH", "0").lower() in {"1", "yes", "true", "on"}


def log(message):
    print("[skills:ecc] " + message, file=sys.stderr)


def atomic_write(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".bootstrap-", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            stream.write(content)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def stop_child(process):
    if process.poll() is None:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        process.wait()


def claude(*args, capture=False, values=None):
    # Management commands must not prompt or run ECC lifecycle automation.
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", ECC_HOOKS_ENABLED="false")
    command = ["claude"]
    if (args[0] == "install" and not REFRESH and os.environ.get("DOCKERFILES_AI_PLUGIN_SEEDS") == "1"
            and SEED.is_dir()):
        command = ["bash", "/usr/local/bin/with-plugin-source.sh", "ecc"]
    process = subprocess.Popen(
        [*command, "plugin", *args],
        stdin=subprocess.DEVNULL if values is None else subprocess.PIPE,
        stdout=subprocess.PIPE if capture else None,
        text=True, env=env, start_new_session=True,
    )
    try:
        output, _ = process.communicate(json.dumps(values) if values is not None else None, timeout=180)
        if process.returncode:
            raise subprocess.CalledProcessError(process.returncode, process.args)
    finally:
        stop_child(process)
    if capture:
        return json.loads(output)


def installed_directory():
    records = json.loads((PLUGINS_ROOT / "installed_plugins.json").read_text())
    installations = records.get("plugins", {}).get(PLUGIN, [])
    installation = next((entry for entry in installations if entry.get("scope") == "user"), None)
    if installation is None or installation.get("gitCommitSha") != REVISION:
        raise RuntimeError("ECC install record does not match the reviewed commit")
    plugin_path = Path(installation.get("installPath", "")).resolve()
    expected_path = (PLUGINS_ROOT / "cache").resolve() / MARKETPLACE / "ecc" / VERSION
    if plugin_path != expected_path:
        raise RuntimeError("ECC install path is outside its dedicated version directory")
    return plugin_path


def reviewed_files(plugin_path):
    files = {}
    for name, digest in MANIFESTS.items():
        path = plugin_path / name
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 8 * 1024**2:
            raise RuntimeError("ECC " + name + " is not a regular reviewed manifest")
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != digest:
            raise RuntimeError("ECC " + name + " differs from the reviewed dependency manifest")
        files[name] = data
    return files


def npm_command(staging_path):
    global_config = staging_path / "empty-global-npmrc"
    global_config.write_text("")
    return ["npm", "ci", "--omit=dev", "--ignore-scripts", "--no-audit", "--no-fund",
            "--update-notifier=false", "--registry=https://registry.npmjs.org", "--userconfig=/dev/null",
            "--globalconfig=" + str(global_config), "--cache=" + str(STATE / "npm-cache")]


def prepare_from_mirror(resources):
    if REFRESH or os.environ.get("DOCKERFILES_AI_PLUGIN_SEEDS") != "1" or not SEED.is_dir():
        return None
    settings = {"http_proxy", "https_proxy", "all_proxy", "no_proxy", "npm_token", "node_auth_token",
                "ssl_cert_file", "ssl_cert_dir", "node_extra_ca_certs", "node_options"}
    if (any(key.lower() in settings or key.lower().startswith("npm_config_") for key in os.environ)
            or any(os.path.lexists(Path.home() / name) for name in (".npmrc", ".netrc", ".git-credentials"))):
        return None
    try:
        # Local objects only. The two pinned SHA-256 values still apply even if
        # a mount contains unexpected Git configuration or replacement objects.
        git = ["/usr/bin/git", "-c", "safe.directory=" + str(SEED), "--git-dir=" + str(SEED)]
        env = {"PATH": "/usr/bin:/bin", "HOME": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1",
               "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_ALLOW_PROTOCOL": "", "GIT_NO_REPLACE_OBJECTS": "1",
               "GIT_TERMINAL_PROMPT": "0", "GIT_NO_LAZY_FETCH": "1"}
        def local_git(*args):
            return subprocess.check_output([*git, *args], env=env, stdin=subprocess.DEVNULL,
                                           stderr=subprocess.DEVNULL, timeout=3).strip(b"\n")
        if (local_git("rev-parse", "--verify", "HEAD^{commit}").decode() != REVISION
                or local_git("config", "--local", "--get", "remote.origin.url") != b"https://github.com/affaan-m/ECC.git"):
            return None
        files = {}
        for name, digest in MANIFESTS.items():
            blob = REVISION + ":" + name
            if not 0 < int(local_git("cat-file", "-s", blob)) <= 8 * 1024**2:
                return None
            data = subprocess.check_output([*git, "cat-file", "blob", blob], env=env, stdin=subprocess.DEVNULL,
                                           stderr=subprocess.DEVNULL, timeout=3)
            if hashlib.sha256(data).hexdigest() != digest:
                return None
            files[name] = data
        staging = Path(resources.enter_context(tempfile.TemporaryDirectory(prefix=".dockerfiles-ecc-deps-", dir=PLUGINS_ROOT)))
        for name, data in files.items():
            (staging / name).write_bytes(data)
        process = subprocess.Popen(npm_command(staging), cwd=staging, stdin=subprocess.DEVNULL,
                                   env={"PATH": os.environ["PATH"], "HOME": str(staging)}, start_new_session=True)
        resources.callback(stop_child, process)
        return staging, process, resources
    except (OSError, ValueError, subprocess.SubprocessError):
        resources.close()
        return None


def install_runtime_dependencies(prepared=None):
    plugin_path = installed_directory()
    files = reviewed_files(plugin_path)

    # Claude's installer cannot apply npm overrides. Stage the reviewed lockfile
    # separately so plugin/user npm configuration and lifecycle scripts cannot
    # change this install, and a failure keeps the existing modules usable.
    with tempfile.TemporaryDirectory(prefix=".dockerfiles-ecc-deps-", dir=plugin_path) as transaction:
        staging_path = Path(transaction)
        staged = False
        deadline = time.monotonic() + 180
        for name, data in files.items():
            (staging_path / name).write_bytes(data)
        if prepared is not None:
            candidate, process, preparation = prepared
            try:
                if process.wait(timeout=180) == 0:
                    try:
                        (candidate / "node_modules").rename(staging_path / "node_modules")
                        staged = True
                    except OSError as exc:
                        if exc.errno != errno.EXDEV:
                            raise
            finally:
                preparation.close()
        if not staged:
            subprocess.run(npm_command(staging_path), cwd=staging_path, stdin=subprocess.DEVNULL,
                           timeout=max(0.1, deadline - time.monotonic()), check=True)
        subprocess.run(
            ["node", "-e", "for (const name of ['sql.js', 'ajv', 'js-yaml', '@iarna/toml']) require(name);"],
            cwd=staging_path, stdin=subprocess.DEVNULL, timeout=30, check=True,
        )
        if installed_directory() != plugin_path:
            raise RuntimeError("ECC install directory changed during dependency setup")
        reviewed_files(plugin_path)
        modules = plugin_path / "node_modules"
        previous_modules = staging_path / "previous-node_modules"
        if modules.exists() or modules.is_symlink():
            modules.rename(previous_modules)
        try:
            (staging_path / "node_modules").rename(modules)
        except OSError:
            if previous_modules.exists() or previous_modules.is_symlink():
                previous_modules.rename(modules)
            raise
        if staged:
            log("Installed verified staged dependencies.")


def main():
    if not REFRESH and MARKER.exists() and MARKER.read_text().strip() == STAMP:
        return
    # A failed explicit refresh must be retried on the next ordinary startup.
    if MARKER.exists():
        MARKER.unlink()
    if shutil.which("claude") is None:
        raise RuntimeError("claude is unavailable; ECC will be retried next startup")

    settings_path = CONFIG / "settings.json"
    settings = json.loads(settings_path.read_text()) if settings_path.exists() else {}
    if not isinstance(settings, dict):
        raise RuntimeError("Claude settings must be a JSON object")
    plugins = claude("list", "--json", capture=True)
    if not isinstance(plugins, list):
        raise RuntimeError("unexpected Claude plugin list format")
    if any(plugin.get("id") in EXISTING_IDS for plugin in plugins):
        log("keeping the existing ECC installation and its settings")
        return
    installed = any(plugin.get("id") == PLUGIN and plugin.get("scope") == "user"
                    for plugin in plugins)
    enabled = settings.get("enabledPlugins", {}).get(PLUGIN)
    if not installed and enabled is False:
        log("keeping the explicitly disabled ECC plugin")
        return
    options = settings.get("pluginConfigs", {}).get(PLUGIN, {}).get("options", {})
    hooks_configured = "hooks_enabled" in options

    catalog = STATE / "marketplace"
    marketplaces = claude("marketplace", "list", "--json", capture=True)
    if not isinstance(marketplaces, list):
        raise RuntimeError("unexpected Claude marketplace list format")
    existing = next((item for item in marketplaces if item.get("name") == MARKETPLACE), None)
    if existing is not None and (
        existing.get("source") != "directory"
        or Path(existing.get("path", "")).resolve() != catalog.resolve()
    ):
        raise RuntimeError("dockerfiles-ecc already names another marketplace; leaving it unchanged")
    manifest = {
        "name": MARKETPLACE,
        "owner": {"name": "hinoshiba/dockerfiles"},
        "plugins": [{
            "name": "ecc",
            "description": "Everything Claude Code, pinned by hinoshiba/dockerfiles",
            # GitHub shorthand can switch to SSH during update in an empty
            # container HOME. Keep this public dependency on HTTPS throughout.
            "source": {"source": "url", "url": "https://github.com/affaan-m/ECC.git",
                       "ref": "v" + VERSION, "sha": REVISION},
        }],
    }
    atomic_write(catalog / ".claude-plugin" / "marketplace.json",
                 json.dumps(manifest, indent=2) + "\n")
    if existing is None:
        claude("marketplace", "add", str(catalog), "--scope", "user")
    else:
        claude("marketplace", "update", MARKETPLACE)

    with contextlib.ExitStack() as resources:
        prepared = None
        if installed:
            # Recover an interrupted native install while preserving hook settings.
            if not hooks_configured:
                claude("configure", PLUGIN, "--values-stdin", values={"hooks_enabled": "false"})
            claude("update", PLUGIN, "--scope", "user")
        else:
            args = ["install", PLUGIN, "--scope", "user"]
            if not hooks_configured:
                args += ["--config", "hooks_enabled=false"]
            prepared = prepare_from_mirror(resources)
            claude(*args)
        install_runtime_dependencies(prepared)
    atomic_write(MARKER, STAMP + "\n")
    log("ECC " + VERSION + " installed; existing hook preferences preserved (new installs default to hooks off)")


try:
    # Let a terminated bootstrap unwind its speculative npm and native CLI jobs.
    def terminate(signum, frame):
        raise SystemExit(128 + signum)
    signal.signal(signal.SIGTERM, terminate)
    # Multiple containers share this persistent Claude directory. Serialize the
    # native CLI changes and module swap so one startup cannot replace another.
    STATE.mkdir(parents=True, exist_ok=True)
    with (STATE / "bootstrap.lock").open("a") as bootstrap_lock:
        fcntl.flock(bootstrap_lock, fcntl.LOCK_EX)
        main()
except (OSError, ValueError, TypeError, AttributeError, RuntimeError, subprocess.SubprocessError) as error:
    log("failed: " + str(error))
    sys.exit(1)
PY
