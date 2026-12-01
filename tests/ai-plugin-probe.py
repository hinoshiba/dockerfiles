"""Exercise the installed full AI profile in an empty disposable Linux guest."""
import ctypes
import errno
import hashlib
import json
import os
from pathlib import Path
import socket
import subprocess
import tempfile


def offline():
    # Preserve Unix IPC for the CLIs. All probe descendants inherit the
    # socket filter, including Git, the plugin companions and hooks.
    class Comparison(ctypes.Structure):
        _fields_ = [('argument', ctypes.c_uint), ('operator', ctypes.c_uint),
                    ('value', ctypes.c_uint64), ('mask', ctypes.c_uint64)]

    seccomp = ctypes.CDLL('libseccomp.so.2')
    seccomp.seccomp_init.restype = ctypes.c_void_p
    context = ctypes.c_void_p(seccomp.seccomp_init(0x7fff0000))  # SCMP_ACT_ALLOW
    if not context.value:
        raise RuntimeError('Could not initialize the guest network filter')
    try:
        syscall = seccomp.seccomp_syscall_resolve_name(b'socket')
        non_unix = Comparison(0, 1, socket.AF_UNIX, 0)  # SCMP_CMP_NE
        deny = 0x00050000 | errno.EACCES  # SCMP_ACT_ERRNO
        if (syscall < 0 or seccomp.seccomp_rule_add_array(context, deny, syscall, 1, ctypes.byref(non_unix))
                or seccomp.seccomp_load(context)):
            raise RuntimeError('Could not enforce the guest network filter')
    finally:
        seccomp.seccomp_release(context)
    for family in (socket.AF_INET, socket.AF_INET6):
        try:
            with socket.socket(family):
                raise RuntimeError('An internet socket was available to the offline probe')
        except PermissionError as error:
            if error.errno != errno.EACCES:
                raise


def run(argv, **kwargs):
    return subprocess.run(argv, capture_output=True, text=True, timeout=30, check=True, **kwargs).stdout


def plugin_status(root, companion, project):
    report = json.loads(run(['node', root / 'scripts' / companion, 'status', '--json'], cwd=project))
    if report.get('recent') != []:
        raise RuntimeError(f'{companion} did not report the empty fixture job list')


def verify_codex(home, project):
    plugin_id = 'cc@sendbird'
    listing = json.loads(run(['codex', 'plugin', 'list', '--marketplace', 'sendbird', '--json']))
    installed, = (plugin for plugin in listing['installed'] if plugin['pluginId'] == plugin_id)
    if not installed['installed'] or not installed['enabled']:
        raise RuntimeError(f'Codex did not enable {plugin_id}')
    manifests = (home / '.codex/plugins/cache/sendbird/cc').glob('*/.codex-plugin/plugin.json')
    manifest, = (path for path in manifests if json.loads(path.read_bytes())['version'] == installed['version'])
    plugin_status(manifest.parents[1], 'claude-companion.mjs', project)
    return {plugin_id: {'version': installed['version'], 'manifestSHA256': hashlib.sha256(manifest.read_bytes()).hexdigest()}}


def verify_security_guidance(plugin, project):
    state = project / 'security-state'
    event = dict(session_id='cold-probe', hook_event_name='UserPromptSubmit', cwd=str(project))
    hooks = plugin / 'hooks'
    env = dict(os.environ, CLAUDE_PLUGIN_ROOT=str(plugin), SECURITY_WARNINGS_STATE_DIR=str(state))
    run(['bash', hooks / 'sg-python.sh', hooks / 'security_reminder_hook.py'],
        cwd=project, input=json.dumps(event), env=env)
    captured = json.loads((state / 'security_warnings_state_cold-probe.json').read_bytes())
    if captured.get('baseline_sha') != run(['git', 'rev-parse', 'HEAD'], cwd=project).strip():
        raise RuntimeError('The security-guidance hook did not capture the fixture Git commit')


def verify_claude(home, project):
    plugins = {entry['id']: entry for entry in json.loads(run(['claude', 'plugin', 'list', '--json']))}
    records = json.loads((home / '.claude/plugins/installed_plugins.json').read_bytes())['plugins']
    result = {}
    for plugin_id in ('codex@openai-codex', 'security-guidance@claude-plugins-official', 'ecc@dockerfiles-ecc'):
        installed = plugins[plugin_id]
        if installed['scope'] != 'user' or not installed['enabled']:
            raise RuntimeError(f'Claude did not enable {plugin_id} for the fixture user')
        record, = (item for item in records[plugin_id] if item['scope'] == 'user')
        plugin = Path(record['installPath']).resolve(strict=True)
        plugin.relative_to((home / '.claude/plugins/cache').resolve(strict=True))
        if plugin_id == 'codex@openai-codex':
            plugin_status(plugin, 'codex-companion.mjs', project)
        elif plugin_id == 'security-guidance@claude-plugins-official':
            verify_security_guidance(plugin, project)
        else:
            run(['node', '-e', "for (const name of ['sql.js', 'ajv', 'js-yaml', '@iarna/toml']) require(name)"], cwd=plugin)
        manifest = plugin / '.claude-plugin/plugin.json'
        result[plugin_id] = {'version': installed['version'], 'gitCommit': record['gitCommitSha'],
                             'manifestSHA256': hashlib.sha256(manifest.read_bytes()).hexdigest()}
    return result


def main():
    if os.getuid() == 0 or os.uname().sysname != 'Linux':
        raise RuntimeError('Run the probe as the ordinary fixture guest user')
    offline()
    home = Path.home()
    with tempfile.TemporaryDirectory(prefix='ai-plugin-') as directory:
        project = Path(directory)
        run(['git', 'init', '--quiet'], cwd=project)
        run(['git', '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
             'commit', '--allow-empty', '--quiet', '-m', 'Fixture'], cwd=project)
        plugins = {**verify_codex(home, project), **verify_claude(home, project)}
        for base in ('.agents', '.claude', '.codex'):
            for name in ('readable-code', 'verify-deliverables'):
                if not (home / base / 'skills' / name / 'SKILL.md').is_file():
                    raise RuntimeError(f'{base} does not expose the {name} skill')
    print('DF_PLUGINS_READY ' + json.dumps(plugins, sort_keys=True), flush=True)


if __name__ == '__main__':
    main()
