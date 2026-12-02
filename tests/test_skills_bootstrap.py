import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / 'dockerfiles/claude-codex/setup_skills.sh'


class SkillsBootstrapTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.home = self.root / 'home with spaces'
        self.home.mkdir()
        self.source = self.root / 'source skills'
        self.source.mkdir()
        self.add_skill('one')
        self.bin = self.root / 'bin'
        self.bin.mkdir()
        self.log = self.root / 'commands'
        self.script = SCRIPT
        for name in ('claude', 'codex', 'npx'):
            file = self.bin / name
            file.write_text('#!/bin/bash\necho "$0 $*" >> "$CALL_LOG"\n'
                            'if [[ -n ${PREFERENCE_LOG:-} ]]; then echo "${CLAUDE_CODE_PLUGIN_PREFER_HTTPS-unset} $*" >> "$PREFERENCE_LOG"; fi\n'
                            'if [[ -n ${REJECT_COMBINED:-} && $* == "plugin install $REJECT_COMBINED --marketplace "* ]]; then exit 2; fi\n'
                            'case "$*" in *"plugin install"*|*"cc-plugin-codex"*) exit "${FAIL_INSTALL:-0}";; esac\n')
            file.chmod(0o755)
        self.env = dict(HOME=str(self.home), PATH=f'{self.bin}:/usr/bin:/bin',
                        CALL_LOG=str(self.log), CODING_SKILLS_SRC=str(self.source),
                        SKILLS_BOOTSTRAP='1', SKILLS_REFRESH='0', ECC_BOOTSTRAP='0')

    def add_skill(self, name):
        ((self.source / name).resolve()).mkdir()
        (self.source / name / 'SKILL.md').write_text(f'---\nname: {name}\ndescription: fixture\n---\n')

    def run_bootstrap(self, scope="all", status=0, **env):
        result = subprocess.run(['bash', str(self.script), scope], env=dict(self.env, **env), cwd=self.root,
                                text=True, capture_output=True)
        self.assertEqual(result.returncode, status, result.stderr)
        return result

    def stage_sources(self, openai_catalog='openai-codex', openai_entries=None):
        mounts = self.root / 'mounts'
        mounts.mkdir()
        for filename in ('setup_skills.sh', 'with-plugin-source.sh'):
            (self.root / filename).write_text((SCRIPT.parent / filename).read_text()
                                              .replace('/run/dockerfiles-ai-plugins', str(mounts)))
        self.script = self.root / 'setup_skills.sh'
        self.env.update(DOCKERFILES_AI_PLUGIN_SEEDS='1', GIT_CONFIG_NOSYSTEM='1')
        for name, repo, market, plugin in [('openai', 'openai/codex-plugin-cc', openai_catalog, 'codex'),
                                           ('official', 'anthropics/claude-plugins-official', 'claude-plugins-official', 'security-guidance')]:
            source = self.root / name
            manifest = source / '.claude-plugin/marketplace.json'
            manifest.parent.mkdir(parents=True)
            entries = [{'name': plugin, 'source': './plugins/' + plugin}]
            if name == 'openai' and openai_entries is not None:
                entries = openai_entries
            manifest.write_text(json.dumps({'name': market, 'plugins': entries}))
            def git(*args):
                subprocess.run(['git', '-C', str(source), *args], env=self.env, capture_output=True, check=True)
            git('init', '-q')
            git('add', '.')
            git('-c', 'user.name=fixture', '-c', 'user.email=fixture@example.invalid', 'commit', '-qm', 'fixture')
            seed = mounts / (name + '.git')
            git('clone', '-q', '--bare', '.', str(seed))
            git('--git-dir=' + str(seed), 'config', 'remote.origin.url', 'https://github.com/' + repo + '.git')

    def test_repo_aliases_resolve_to_same_skills_without_template(self):
        source = REPO / 'dockerfiles/claude-codex/skills'
        for alias in ('.agents/skills', '.claude/skills', '.codex/skills'):
            self.assertTrue((REPO / alias).is_symlink())
            self.assertEqual((REPO / alias).resolve(), source)
            self.assertFalse((REPO / alias / '_template').exists())
            self.assertTrue((REPO / alias / 'readable-code/SKILL.md').is_file())
            self.assertTrue((REPO / alias / 'verify-deliverables/SKILL.md').is_file())

    def test_new_image_skills_are_discovered_after_existing_bootstrap(self):
        self.run_bootstrap()
        first_calls = self.log.read_text()
        self.add_skill('two')
        self.run_bootstrap()
        self.assertEqual(first_calls, self.log.read_text())
        for directory in ('.agents/skills', '.claude/skills', '.codex/skills'):
            for name in ('one', 'two'):
                self.assertEqual((self.home / directory / name).resolve(), (self.source / name).resolve())

    def test_owned_directory_and_unrelated_broken_symlink_are_preserved(self):
        owned = self.home / '.claude/skills/one'
        owned.mkdir(parents=True)
        (owned / 'SKILL.md').write_text('user-owned')
        link = self.home / '.codex/skills/one'
        link.parent.mkdir(parents=True)
        link.symlink_to('/missing/user-owned-skill')
        self.run_bootstrap(SKILLS_REFRESH='1')
        self.assertEqual((owned / 'SKILL.md').read_text(), 'user-owned')
        self.assertEqual(list(owned.iterdir()), [owned / 'SKILL.md'])
        self.assertEqual(os.readlink(link), '/missing/user-owned-skill')

    def test_failure_does_not_record_success_and_retries(self):
        self.run_bootstrap(FAIL_INSTALL='1')
        for sentinel in ('.claude/.standard-skills.bootstrap', '.codex/.cc-plugin-codex.bootstrap'):
            self.assertFalse((self.home / sentinel).exists())
        self.run_bootstrap()
        for sentinel in ('.claude/.standard-skills.bootstrap', '.codex/.cc-plugin-codex.bootstrap'):
            self.assertTrue((self.home / sentinel).is_file())

    def test_one_blocked_directory_does_not_block_other_agents(self):
        (self.home / '.agents').write_text('user-owned file')
        self.run_bootstrap()
        self.assertEqual((self.home / '.agents').read_text(), 'user-owned file')
        for directory in ('.claude/skills', '.codex/skills'):
            self.assertTrue((self.home / directory / 'one/SKILL.md').is_file())

    def test_disabled_bootstrap_is_a_noop(self):
        self.run_bootstrap(SKILLS_BOOTSTRAP='0')
        self.assertFalse(self.log.exists())
        self.assertEqual(list(self.home.iterdir()), [])

    def test_empty_user_state_combines_registration_and_user_install(self):
        self.stage_sources()
        # The published AI stage has Python and does not install jq.
        jq = self.bin / 'jq'
        jq.write_text('#!/bin/sh\nexit 127\n')
        jq.chmod(0o755)
        (self.home / '.claude.json').touch()  # The launcher mounts this empty file on first use.
        self.run_bootstrap('claude')
        self.assertEqual(self.log.read_text().splitlines(), [
            f'{self.bin}/claude plugin install codex --marketplace openai/codex-plugin-cc --scope user',
            f'{self.bin}/claude plugin install security-guidance --marketplace anthropics/claude-plugins-official --scope user',
        ])

    def test_only_failed_combined_install_retries_with_explicit_marketplace(self):
        self.stage_sources()
        preferences = self.root / 'preferences'
        self.run_bootstrap('claude', REJECT_COMBINED='security-guidance', PREFERENCE_LOG=str(preferences))
        for line in preferences.read_text().splitlines():
            self.assertEqual(line.split()[0], '1' if ' --marketplace ' in line else 'unset', line)
        calls = self.log.read_text()
        self.assertIn('plugin marketplace add anthropics/claude-plugins-official', calls)
        self.assertIn('plugin install security-guidance@claude-plugins-official --scope user', calls)
        self.assertNotIn('plugin marketplace add openai/codex-plugin-cc', calls)
        self.assertTrue((self.home / '.claude/.standard-skills.bootstrap').is_file())

    def test_custom_transport_preference_keeps_the_qualified_install(self):
        self.stage_sources()
        for value in ('0', '', 'custom'):
            with self.subTest(value=value), tempfile.TemporaryDirectory(dir=self.root) as home:
                preferences = Path(home) / 'preferences'
                self.run_bootstrap('claude', HOME=home, PREFERENCE_LOG=str(preferences),
                                   CLAUDE_CODE_PLUGIN_PREFER_HTTPS=value)
                calls = preferences.read_text().splitlines()
                self.assertIn(value + ' plugin install codex@openai-codex --scope user', calls)
                self.assertIn(value + ' plugin install security-guidance@claude-plugins-official --scope user', calls)
                self.assertTrue(all(call.startswith(value + ' ') and ' --marketplace ' not in call for call in calls))

    def test_two_launchers_sharing_an_empty_home_register_once(self):
        self.stage_sources()
        launches = [subprocess.Popen(['bash', str(self.script), 'claude'], env=self.env, cwd=self.root,
                                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True) for _ in range(2)]
        output = []
        for launch in launches:
            log, _ = launch.communicate(timeout=10)
            self.assertEqual(launch.returncode, 0, log)
            output.append(log)
        self.assertEqual(sum('already bootstrapped' in log for log in output), 1)
        self.assertEqual(len(self.log.read_text().splitlines()), 2)

    def test_renamed_marketplace_keeps_the_expected_plugin_id(self):
        self.stage_sources(openai_catalog='changed-name')
        self.run_bootstrap('claude')
        calls = self.log.read_text()
        self.assertNotIn('plugin install codex --marketplace', calls)
        self.assertIn('plugin install codex@openai-codex --scope user', calls)
        self.assertIn('plugin install security-guidance --marketplace', calls)

    def test_duplicate_catalog_plugin_with_external_source_retries_qualified_id(self):
        self.stage_sources(openai_entries=[{'name': 'codex', 'source': './plugins/codex'},
                                          {'name': 'codex', 'source': {'source': 'github', 'repo': 'example/other'}}])
        self.run_bootstrap('claude')
        calls = self.log.read_text()
        self.assertNotIn('plugin install codex --marketplace', calls)
        self.assertIn('plugin install codex@openai-codex --scope user', calls)
        self.assertIn('plugin install security-guidance --marketplace', calls)

    def test_refresh_and_configured_profiles_keep_explicit_registration(self):
        self.stage_sources()
        project = self.root / 'configured project'
        (project / '.claude').mkdir(parents=True)
        (project / '.claude/settings.local.json').write_text('{}')
        cases = [({}, '.claude/settings.json'), ({}, '.claude.json'), ({}, '.claude/plugins/known_marketplaces.json'),
                 ({'SKILLS_REFRESH': '1'}, None), ({'CLAUDE_CONFIG_DIR': '/custom'}, None),
                 ({'CLAUDE_CODE_PLUGIN_SEED_DIR': '/custom'}, None), ({'WORK_DIR': str(project)}, None)]
        for overrides, state in cases:
            with self.subTest(overrides=overrides, state=state), tempfile.TemporaryDirectory(dir=self.root) as home:
                if state:
                    path = Path(home) / state
                    path.parent.mkdir(exist_ok=True, parents=True)
                    path.write_text('{"fixture":"unchanged"}')
                self.log.unlink(missing_ok=True)
                self.run_bootstrap('claude', HOME=home, **overrides)
                calls = self.log.read_text()
                self.assertNotIn('--marketplace', calls)
                self.assertIn('plugin marketplace add openai/codex-plugin-cc', calls)
                self.assertIn('plugin install security-guidance@claude-plugins-official --scope user', calls)
                if overrides.get('SKILLS_REFRESH'):
                    self.assertIn('plugin update codex@openai-codex', calls)
                if state:
                    self.assertEqual(path.read_text(), '{"fixture":"unchanged"}')

    def test_on_demand_scopes_prepare_only_the_requested_tool(self):
        self.run_bootstrap('local')
        self.assertFalse(self.log.exists())
        self.assertTrue((self.home / '.claude/skills/one/SKILL.md').is_file())
        self.run_bootstrap('codex', FAIL_INSTALL='1', status=1)
        self.assertFalse((self.home / '.codex/.cc-plugin-codex.bootstrap').exists())
        self.run_bootstrap('codex')
        self.assertNotIn('plugin marketplace add', self.log.read_text())
        self.assertTrue((self.home / '.codex/.cc-plugin-codex.bootstrap').exists())
        self.log.unlink()
        self.run_bootstrap('claude', FAIL_INSTALL='1', status=1)
        self.assertFalse((self.home / '.claude/.standard-skills.bootstrap').exists())
        self.run_bootstrap('claude')
        self.assertNotIn('cc-plugin-codex@latest', self.log.read_text())
        self.assertTrue((self.home / '.claude/.standard-skills.bootstrap').is_file())
