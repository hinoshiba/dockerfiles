"""Run as a nonroot Linux user with a genuine Claude CLI and /run/dockerfiles-ai-plugins mirrors.

Use a disposable guest with networking disabled. An optional argument selects setup_skills.sh.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile


PLUGINS = {'codex@openai-codex': 'openai/codex-plugin-cc',
           'security-guidance@claude-plugins-official': 'anthropics/claude-plugins-official'}


def check(home, script):
    env = {'PATH': os.environ['PATH'], 'HOME': str(home), 'DOCKERFILES_AI_PLUGIN_SEEDS': '1',
           'ECC_BOOTSTRAP': '0', 'LANG': 'C.UTF-8'}

    def run(*command):
        return subprocess.run(command, env=env, cwd=home, capture_output=True, text=True,
                              timeout=30, check=True).stdout

    def plugins():
        return {item['id']: item for item in json.loads(run('claude', 'plugin', 'list', '--json'))}

    first = run('bash', script, 'claude')
    assert first.count('--install-standard') == 2 and 'plugin marketplace add' not in first, first
    marketplaces = {item['name']: item for item in json.loads(run('claude', 'plugin', 'marketplace', 'list', '--json'))}
    installed = plugins()
    settings = json.loads((home / '.claude/settings.json').read_bytes())
    for plugin, repo in PLUGINS.items():
        assert f'Installed {plugin} with its verified marketplace in user scope.' in first, first
        market = plugin.split('@')[1]
        assert (marketplaces[market]['source'], marketplaces[market]['repo']) == ('github', repo)
        assert settings['extraKnownMarketplaces'][market]['source'] == {'source': 'github', 'repo': repo}
        assert settings['enabledPlugins'][plugin] is True
        assert installed[plugin]['enabled'] is True and installed[plugin]['scope'] == 'user'
        assert Path(installed[plugin]['installPath']).is_dir()
    plugin = 'codex@openai-codex'
    run('claude', 'plugin', 'disable', plugin, '--scope', 'user')
    assert 'already bootstrapped' in run('bash', script, 'claude')
    assert plugins()[plugin]['enabled'] is False
    print(run('claude', '--version').strip(), 'verified both user installations, GitHub sources and retained disable')


if __name__ == '__main__':
    if sys.platform != 'linux' or os.getuid() == 0:
        raise SystemExit('Use an ordinary user in a disposable Linux guest.')
    script = Path(sys.argv[1] if len(sys.argv) > 1 else '/usr/local/bin/setup_skills.sh').resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix='standard-claude-') as directory:
        check(Path(directory), script)
