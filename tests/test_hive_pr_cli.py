#!/usr/bin/env python3
"""Tests for hive's PR CLI selection: gh-org config and GitHub remotes (#66).

Every test that reaches git runs it against a temporary global config
(GIT_CONFIG_GLOBAL, with GIT_CONFIG_NOSYSTEM=1), so the real ~/.gitconfig is
never read. `ssh`, `gh`, `fj` and the per-owner programs are fakes on PATH
that log their argv, so a test proves which program a lookup really ran.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

_SCRIPTS_DIR = Path(__file__).resolve().parents[1] / 'scripts'
sys.path.insert(0, str(_SCRIPTS_DIR))
import hive


# A fake program: logs its name and argv as one JSON line, then answers.
# `ssh -G` resolves two aliases (one to github.com, one to ssh.github.com),
# fails for `broken-host`, and sleeps FAKE_SSH_SLEEP seconds first. A PR CLI
# prints FAKE_STDOUT_<NAME> and exits FAKE_RC_<NAME>, read from the test's
# environment.
_FAKE = '''#!{python}
import json, os, sys, time
name = os.path.basename(sys.argv[0])
with open({log!r}, 'a') as log:
    log.write(json.dumps([name] + sys.argv[1:]) + '\\n')
if name == 'ssh':
    time.sleep(float(os.environ.get('FAKE_SSH_SLEEP', '0')))
    host = sys.argv[-1]
    if host == 'broken-host':
        sys.stderr.write('ssh: broken config line 3\\n')
        sys.exit(255)
    aliases = {{'github-someorg': 'github.com',
               'github-443': 'ssh.github.com',
               'forge-alias': 'forge.example.com'}}
    print('user git')
    print('hostname ' + aliases.get(host, host))
    sys.exit(0)
sys.stdout.write(os.environ.get('FAKE_STDOUT_' + name.upper(), '[]'))
sys.exit(int(os.environ.get('FAKE_RC_' + name.upper(), '0')))
'''

_GIT_ID = ['-c', 'user.name=hive-test', '-c', 'user.email=hive@test.invalid']


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Isolated global git config, fake programs first on PATH, fresh caches."""
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    log = tmp_path / 'calls.jsonl'
    for name in ('ssh', 'gh', 'fj', 'ghsomeorg', 'myforge', 'myforgeacme', 'myfj'):
        program = bin_dir / name
        program.write_text(_FAKE.format(python=sys.executable, log=str(log)))
        program.chmod(0o755)
    config = tmp_path / 'gitconfig'
    monkeypatch.setenv('GIT_CONFIG_GLOBAL', str(config))
    monkeypatch.setenv('GIT_CONFIG_NOSYSTEM', '1')
    monkeypatch.setenv('PATH', f'{bin_dir}{os.pathsep}{os.environ["PATH"]}')
    monkeypatch.setattr(hive, '_gh_org_config', None)
    monkeypatch.setattr(hive, '_forge_host_config', None)
    monkeypatch.setattr(hive, '_ssh_hostnames', {})
    monkeypatch.setattr(hive, '_ssh_host_locks', {})
    hive_root = tmp_path / 'hive'
    hive_root.mkdir()

    class Env:
        def __init__(self):
            self.config = config
            self.tmp = tmp_path
            self.hive = hive_root

        def write_config(self, text: str) -> None:
            config.write_text(text)

        def calls(self) -> list[list[str]]:
            if not log.exists():
                return []
            return [json.loads(line) for line in log.read_text().splitlines()]

        def programs(self) -> list[str]:
            return [call[0] for call in self.calls()]

        def repo(self, remote: str, branch: str = 'feat/thing') -> Path:
            """A repo in the hive with one commit, on `branch`."""
            path = hive_root / f'repo-{len(list(hive_root.iterdir()))}'
            subprocess.run(['git', 'init', '-q', '-b', 'main', str(path)],
                           check=True)
            git = ['git', '-C', str(path)]
            subprocess.run([*git, 'config', 'remote.origin.url', remote],
                           check=True)
            subprocess.run([*git, *_GIT_ID, 'commit', '-q', '--allow-empty',
                            '-m', 'init'], check=True)
            subprocess.run([*git, 'checkout', '-q', '-b', branch], check=True)
            return path

        def tip(self, repo: Path) -> str:
            return subprocess.run(
                ['git', '-C', str(repo), 'rev-parse', 'HEAD'], check=True,
                capture_output=True, text=True).stdout.strip()

    return Env()


def _raise(exc):
    def run(*_args, **_kwargs):
        raise exc
    return run


# --- parsing `git config -z --get-regexp` output ------------------------------


class TestParseGhOrgCommands:
    def test_no_entries(self):
        assert hive._parse_gh_org_commands('') == {}

    def test_only_the_command_variable_counts(self):
        raw = ('gh-org.someorg.other\nghother\0'
               'gh-org.someorg.commandx\nghx\0'
               'gh-org.command\nghbare\0')
        assert hive._parse_gh_org_commands(raw) == {}

    def test_last_entry_wins_without_regard_to_case(self):
        raw = ('gh-org.someorg.command\nfirst\0'
               'gh-org.otherorg.command\nghother\0'
               'gh-org.SomeOrg.command\nsecond\0')
        assert hive._parse_gh_org_commands(raw) == {
            'someorg': 'second', 'otherorg': 'ghother'}

    def test_newline_in_a_value_is_not_a_phantom_owner(self):
        raw = 'gh-org.someorg.command\nghsomeorg\ngh-org.phantom.command x\0'
        assert hive._parse_gh_org_commands(raw) == {
            'someorg': 'ghsomeorg\ngh-org.phantom.command x'}

    @pytest.mark.parametrize('raw', [
        'gh-org.someorg.command\0',
        'gh-org.someorg.command\n\0',
        'gh-org.someorg.command\n   \0',
        'gh-org.someorg.command\n\t\n\0',
    ])
    def test_blank_or_valueless_entry_is_skipped(self, raw):
        assert hive._parse_gh_org_commands(raw) == {}

    def test_blank_entry_after_a_program_keeps_the_program(self):
        raw = ('gh-org.someorg.command\nghsomeorg\0'
               'gh-org.someorg.command\n  \0'
               'gh-org.SomeOrg.command\0')
        assert hive._parse_gh_org_commands(raw) == {'someorg': 'ghsomeorg'}

    def test_value_is_trimmed(self):
        raw = 'gh-org.someorg.command\n  ghsomeorg \t\0'
        assert hive._parse_gh_org_commands(raw) == {'someorg': 'ghsomeorg'}

    def test_value_is_otherwise_kept_verbatim(self):
        """A single program: no splitting, no shell, no ~ expansion."""
        raw = 'gh-org.someorg.command\n~/bin/gh someorg --flag\0'
        assert hive._parse_gh_org_commands(raw) == {
            'someorg': '~/bin/gh someorg --flag'}


# --- reading the global git config --------------------------------------------


class TestReadGhOrgConfig:
    def test_missing_file_is_no_entries(self, env):
        assert not env.config.exists()
        assert hive._read_gh_org_config() == ({}, None)

    def test_config_without_entries_is_no_entries(self, env):
        env.write_config('[user]\n\tname = someone\n')
        assert hive._read_gh_org_config() == ({}, None)

    @pytest.mark.skipif(os.geteuid() == 0, reason='root reads any file')
    def test_unreadable_file_is_no_entries(self, env):
        env.write_config('[gh-org "someorg"]\n\tcommand = ghsomeorg\n')
        env.config.chmod(0)
        try:
            assert hive._read_gh_org_config() == ({}, None)
        finally:
            env.config.chmod(0o600)

    def test_real_git_output_other_variables_duplicates_and_case(self, env):
        env.write_config(
            '[gh-org "someorg"]\n\tcommand = first\n\tother = ignored\n'
            '[gh-org "OtherOrg"]\n\tcommand = ghother\n'
            '[gh-org "SomeOrg"]\n\tcommand = second\n')
        assert hive._read_gh_org_config() == (
            {'someorg': 'second', 'otherorg': 'ghother'}, None)

    def test_real_git_newline_value_is_one_value(self, env):
        env.write_config('[gh-org "someorg"]\n'
                         '\tcommand = "ghsomeorg\\ngh-org.phantom.command x"\n')
        assert hive._read_gh_org_config() == (
            {'someorg': 'ghsomeorg\ngh-org.phantom.command x'}, None)

    def test_entry_in_an_included_file_counts(self, env):
        (env.tmp / 'orgs.inc').write_text(
            '[gh-org "someorg"]\n\tcommand = ghsomeorg\n')
        env.write_config('[include]\n\tpath = orgs.inc\n')
        assert hive._read_gh_org_config() == ({'someorg': 'ghsomeorg'}, None)

    def test_only_the_global_file_counts(self, env, monkeypatch):
        """Entries from `-c`/GIT_CONFIG_COUNT and a repo's own config don't."""
        env.write_config('[gh-org "someorg"]\n\tcommand = ghsomeorg\n')
        repo = env.repo('https://github.com/someorg/widget.git')
        subprocess.run(['git', '-C', str(repo), 'config',
                        'gh-org.localorg.command', 'ghlocal'], check=True)
        monkeypatch.chdir(repo)
        monkeypatch.setenv('GIT_CONFIG_COUNT', '1')
        monkeypatch.setenv('GIT_CONFIG_KEY_0', 'gh-org.envorg.command')
        monkeypatch.setenv('GIT_CONFIG_VALUE_0', 'ghenv')
        assert hive._read_gh_org_config() == ({'someorg': 'ghsomeorg'}, None)

    @pytest.mark.parametrize(('entries', 'expected'), [
        ('\tcommand =\n', {}),
        ('\tcommand\n', {}),
        ('\tcommand = "   "\n', {}),
        ('\tcommand = "  ghx  "\n', {'someorg': 'ghx'}),
        ('\tcommand = ghx\n\tcommand =\n', {'someorg': 'ghx'}),
    ])
    def test_real_git_blank_entries(self, env, entries, expected):
        env.write_config(f'[gh-org "someorg"]\n{entries}')
        assert hive._read_gh_org_config() == (expected, None)

    def test_malformed_file_is_an_error_with_gits_text(self, env):
        env.write_config('[gh-org "someorg"\n\tcommand = ghsomeorg\n')
        commands, error = hive._read_gh_org_config()
        assert commands == {}
        assert error.startswith('fatal: bad config line ')
        assert str(env.config) in error

    def test_missing_git_is_an_error(self, monkeypatch):
        monkeypatch.setattr(hive.subprocess, 'run',
                            _raise(FileNotFoundError(2, 'No such file')))
        commands, error = hive._read_gh_org_config()
        assert commands == {}
        assert error == 'git config: [Errno 2] No such file'


class TestGhOrgCommand:
    def test_owner_without_entry_uses_plain_gh(self, env):
        env.write_config('[gh-org "someorg"]\n\tcommand = ghsomeorg\n')
        assert hive._gh_org_command('otherowner') == 'gh'
        assert hive._gh_org_command('') == 'gh'

    def test_owner_matches_without_regard_to_case(self, env):
        env.write_config('[gh-org "SomeOrg"]\n\tcommand = ghsomeorg\n')
        assert hive._gh_org_command('someorg') == 'ghsomeorg'
        assert hive._gh_org_command('SOMEORG') == 'ghsomeorg'

    @pytest.mark.parametrize('entry', [
        '\tcommand\n', '\tcommand =\n', '\tcommand = "  "\n'])
    def test_blank_only_entry_uses_plain_gh(self, env, entry):
        env.write_config(f'[gh-org "someorg"]\n{entry}')
        assert hive._gh_org_command('someorg') == 'gh'

    def test_malformed_config_fails_every_owner(self, env):
        env.write_config('[gh-org "someorg"\n')
        for owner in ('someorg', 'otherowner'):
            with pytest.raises(hive._PrCliError,
                               match='^gh-org config: fatal: bad config'):
                hive._gh_org_command(owner)

    def test_config_is_read_once_per_invocation(self, env, monkeypatch):
        env.write_config('[gh-org "someorg"]\n\tcommand = ghsomeorg\n')
        real = hive._read_gh_org_config
        reads = []
        monkeypatch.setattr(hive, '_read_gh_org_config',
                            lambda: reads.append(1) or real())
        for owner in ('someorg', 'otherowner', 'someorg'):
            hive._gh_org_command(owner)
        assert len(reads) == 1

    def test_an_error_is_also_read_once(self, env, monkeypatch):
        env.write_config('[gh-org "someorg"\n')
        real = hive._read_gh_org_config
        reads = []
        monkeypatch.setattr(hive, '_read_gh_org_config',
                            lambda: reads.append(1) or real())
        for _ in range(3):
            with pytest.raises(hive._PrCliError):
                hive._gh_org_command('someorg')
        assert len(reads) == 1


# --- recognizing GitHub remotes -----------------------------------------------


class TestGithubRemotes:
    @pytest.mark.parametrize(('remote', 'expected'), [
        ('https://github.com/SomeOrg/widget', ('github.com', 'SomeOrg', False)),
        ('https://user@github.com/someorg/widget',
         ('github.com', 'someorg', False)),
        ('git@github.com:someorg/widget', ('github.com', 'someorg', True)),
        ('git@github-someorg:someorg/widget',
         ('github-someorg', 'someorg', True)),
        ('ssh://git@github-someorg/someorg/widget',
         ('github-someorg', 'someorg', True)),
        ('ssh://git@ssh.github.com:443/someorg/widget',
         ('ssh.github.com', 'someorg', True)),
        ('github-someorg:/someorg/widget', ('github-someorg', 'someorg', True)),
        ('/srv/git/someorg/widget', ('', '', False)),
        ('../widget', ('', '', False)),
        ('', ('', '', False)),
        ('ssh://git@[host/someorg/widget', ('', '', False)),
    ])
    def test_host_and_owner(self, remote, expected):
        assert hive._remote_host_owner(remote) == expected

    @pytest.mark.parametrize(('remote', 'github'), [
        ('git@github-someorg:someorg/widget', True),
        ('ssh://git@github-someorg/someorg/widget', True),
        ('git@github-443:someorg/widget', True),
        ('git@forgejo.example:acme/widget', False),
        ('ssh://git@forgejo.example/acme/widget', False),
    ])
    def test_ssh_remotes_resolve_through_ssh_config(self, env, remote, github):
        assert hive._is_github_remote(remote) is github
        host = hive._remote_host_owner(remote)[0]
        assert env.calls() == [['ssh', '-G', '--', host]]

    @pytest.mark.parametrize(('remote', 'github'), [
        ('git@github.com:someorg/widget', True),
        ('https://github.com/someorg/widget', True),
        ('ssh://git@ssh.github.com:443/someorg/widget', True),
        ('https://github-someorg/someorg/widget', False),
        ('https://git.example.com/acme/widget', False),
        ('/srv/git/someorg/widget', False),
        ('-oProxyCommand=x:someorg/widget', False),
    ])
    def test_other_remotes_never_run_ssh(self, env, remote, github):
        assert hive._is_github_remote(remote) is github
        assert env.calls() == []

    def test_each_ssh_host_resolves_once(self, env):
        for _ in range(3):
            assert hive._is_github_remote('git@github-someorg:someorg/widget')
            assert not hive._is_github_remote('git@forgejo.example:acme/w')
        assert sorted(call[-1] for call in env.calls()) == [
            'forgejo.example', 'github-someorg']

    def test_concurrent_lookups_of_one_host_run_ssh_once(self, env,
                                                         monkeypatch):
        monkeypatch.setenv('FAKE_SSH_SLEEP', '0.3')
        results = []

        def resolve():
            results.append(hive._ssh_hostname('github-someorg'))

        threads = [threading.Thread(target=resolve) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert results == [('github.com', None)] * 8
        assert env.programs() == ['ssh']

    def test_a_failed_resolution_is_remembered_too(self, env):
        for _ in range(3):
            assert hive._ssh_hostname('broken-host') == (
                'broken-host', 'could not resolve SSH host broken-host: '
                'ssh: broken config line 3')
            assert hive._pr_cli_for_remote(
                'git@broken-host:acme/widget') == ('fj', 'fj')
        assert env.programs() == ['ssh']

    def test_ssh_timeout_falls_back_to_the_literal_host(self, env,
                                                        monkeypatch):
        """A slow ssh config never costs a Forgejo lookup, as on main."""
        monkeypatch.setattr(hive, '_SSH_RESOLVE_TIMEOUT', 0.2)
        monkeypatch.setenv('FAKE_SSH_SLEEP', '5')
        for _ in range(2):
            assert hive._pr_cli_for_remote(
                'ssh://git@forgejo.example/acme/widget') == ('fj', 'fj')
        assert hive._ssh_hostname('forgejo.example') == (
            'forgejo.example', 'could not resolve SSH host forgejo.example: '
            'ssh -G timed out after 0.2s')
        assert env.programs() == ['ssh']

    def test_missing_ssh_says_the_host_could_not_be_resolved(self,
                                                             monkeypatch):
        monkeypatch.setattr(hive, '_ssh_hostnames', {})
        monkeypatch.setattr(hive.subprocess, 'run',
                            _raise(FileNotFoundError(2, 'No such file')))
        assert hive._ssh_hostname('github-someorg') == (
            'github-someorg',
            'could not resolve SSH host github-someorg: ssh: No such file')
        assert not hive._is_github_remote('git@github-someorg:someorg/w')


class TestPrCliForRemote:
    def test_alias_remote_uses_its_owners_program(self, env):
        env.write_config('[gh-org "someorg"]\n\tcommand = ghsomeorg\n')
        assert hive._pr_cli_for_remote(
            'git@github-someorg:SomeOrg/widget') == ('gh', 'ghsomeorg')

    @pytest.mark.parametrize('remote', [
        'ssh://git@ssh.github.com:443/someorg/widget',
        'git@github-443:someorg/widget',
    ])
    def test_ssh_github_host_is_github(self, env, remote):
        env.write_config('[gh-org "someorg"]\n\tcommand = ghsomeorg\n')
        assert hive._pr_cli_for_remote(remote) == ('gh', 'ghsomeorg')

    def test_forgejo_remote_uses_fj_without_reading_gh_org_config(
            self, env, monkeypatch):
        monkeypatch.setattr(hive, '_read_gh_org_config', _raise(AssertionError))
        assert hive._pr_cli_for_remote(
            'https://git.example.com/acme/widget') == ('fj', 'fj')

    def test_malformed_config_fails_all_hosts(self, env):
        env.write_config('[gh-org "someorg"\n')
        with pytest.raises(hive._PrCliError, match='bad config line'):
            hive._pr_cli_for_remote('https://github.com/otherowner/widget')
        with pytest.raises(hive._PrCliError, match='bad config line'):
            hive._pr_cli_for_remote('https://git.example.com/acme/widget')

    def test_forge_host_command_defaults_to_gh_dialect(self, env):
        env.write_config('[forge-host "forge.example.com"]\n'
                         '\tcommand = myforge\n')
        assert hive._pr_cli_for_remote(
            'https://forge.example.com/acme/widget') == ('gh', 'myforge')

    def test_forge_host_ssh_alias_resolves_before_lookup(self, env):
        env.write_config('[forge-host "forge.example.com"]\n'
                         '\tcommand = myforge\n')
        assert hive._pr_cli_for_remote(
            'ssh://git@forge-alias/acme/widget.git') == ('gh', 'myforge')
        assert env.calls() == [['ssh', '-G', '--', 'forge-alias']]

    def test_forge_host_owner_overrides_host_and_inherits_dialect(self, env):
        env.write_config(
            '[forge-host "forge.example.com"]\n'
            '\tcommand = myforge\n'
            '\tdialect = fj\n'
            '[forge-host "forge.example.com/acme"]\n'
            '\tcommand = myforgeacme\n')
        assert hive._pr_cli_for_remote(
            'ssh://git@forge-alias/Acme/widget') == ('fj', 'myforgeacme')
        assert hive._pr_cli_for_remote(
            'ssh://git@forge-alias/other/widget') == ('fj', 'myforge')

    def test_forge_host_owner_can_override_dialect(self, env):
        env.write_config(
            '[forge-host "forge.example.com"]\n'
            '\tcommand = myforge\n'
            '\tdialect = fj\n'
            '[forge-host "forge.example.com/acme"]\n'
            '\tcommand = myforgeacme\n'
            '\tdialect = gh\n')
        assert hive._pr_cli_for_remote(
            'https://forge.example.com/acme/widget') == ('gh', 'myforgeacme')

    def test_forge_host_owner_dialect_override_does_not_inherit_other_dialect_command(
            self, env):
        env.write_config(
            '[forge-host "forge.example.com"]\n'
            '\tcommand = myforge\n'
            '[forge-host "forge.example.com/legacy"]\n'
            '\tdialect = fj\n'
            '[forge-host "fj.example.com"]\n'
            '\tcommand = myfj\n'
            '\tdialect = fj\n'
            '[forge-host "fj.example.com/modern"]\n'
            '\tdialect = gh\n')
        assert hive._pr_cli_for_remote(
            'https://forge.example.com/legacy/widget') == ('fj', 'fj')
        assert hive._pr_cli_for_remote(
            'https://forge.example.com/other/widget') == ('gh', 'myforge')
        assert hive._pr_cli_for_remote(
            'https://fj.example.com/modern/widget') == ('gh', 'gh')
        assert hive._pr_cli_for_remote(
            'https://fj.example.com/other/widget') == ('fj', 'myfj')

    def test_forge_host_bare_dialect_uses_dialects_default_program(self, env):
        env.write_config('[forge-host "ghe.example.com"]\n\tdialect = gh\n')
        assert hive._pr_cli_for_remote(
            'https://ghe.example.com/acme/widget') == ('gh', 'gh')

    def test_forge_host_unsupported_dialect_fails_closed(self, env):
        env.write_config(
            '[forge-host "forge.example.com"]\n'
            '\tcommand = myforge\n'
            '\tdialect = gitlab\n')
        with pytest.raises(hive._PrCliError, match="unsupported dialect 'gitlab'"):
            hive._pr_cli_for_remote('https://forge.example.com/acme/widget')

    def test_forge_host_owner_unsupported_dialect_fails_closed(self, env):
        env.write_config(
            '[forge-host "forge.example.com"]\n'
            '\tcommand = myforge\n'
            '[forge-host "forge.example.com/acme"]\n'
            '\tdialect = bogus\n')
        with pytest.raises(hive._PrCliError,
                           match="unsupported dialect 'bogus' for forge.example.com/acme"):
            hive._pr_cli_for_remote('https://forge.example.com/acme/widget')

    @pytest.mark.parametrize('remote', [
        '/srv/git/someorg/widget', 'ssh://git@[host/someorg/widget', ''])
    def test_remote_without_a_host_fails(self, env, remote):
        with pytest.raises(hive._PrCliError, match='cannot tell the forge'):
            hive._pr_cli_for_remote(remote)
        assert env.calls() == []


# --- whole lookups through the fake programs ----------------------------------


def _gh_pr(number, state, head, cross=False, title=None):
    return {'number': number, 'title': title or f'PR {number}',
            'state': state, 'headRefOid': head, 'isCrossRepository': cross}


_GH_LIST = ['pr', 'list', '--head', 'feat/thing', '--state', 'all',
            '--limit', '30', '--json',
            'number,title,state,headRefOid,isCrossRepository']


class TestLookupsRunTheChosenProgram:
    def test_pr_check_runs_the_owners_program_through_an_alias(
            self, env, monkeypatch):
        env.write_config('[gh-org "someorg"]\n\tcommand = ghsomeorg\n')
        repo = env.repo('git@github-someorg:SomeOrg/widget.git')
        monkeypatch.setenv('FAKE_STDOUT_GHSOMEORG', json.dumps([
            _gh_pr(7, 'MERGED', env.tip(repo), title='feat: thing')]))
        assert hive._get_pr_info(repo, 'feat/thing') == {
            'number': 7, 'title': 'feat: thing', 'state': 'merged'}
        assert env.calls() == [
            ['ssh', '-G', '--', 'github-someorg'], ['ghsomeorg', *_GH_LIST]]

    def test_pr_check_owner_without_entry_runs_plain_gh(self, env,
                                                        monkeypatch):
        env.write_config('[gh-org "someorg"]\n\tcommand = ghsomeorg\n')
        repo = env.repo('https://github.com/otherowner/widget.git')
        monkeypatch.setenv('FAKE_STDOUT_GH', json.dumps([
            _gh_pr(7, 'MERGED', env.tip(repo))]))
        assert hive._get_pr_info(repo, 'feat/thing')['state'] == 'merged'
        assert env.programs() == ['gh']

    def test_pr_check_forgejo_remote_runs_fj(self, env, monkeypatch):
        env.write_config('[gh-org "acme"]\n\tcommand = ghsomeorg\n')
        monkeypatch.setenv('FAKE_STDOUT_FJ', json.dumps([
            {'number': 3, 'title': 'fix', 'state': 'closed', 'merged': True}]))
        repo = env.repo('https://git.example.com/acme/widget.git', 'fix/x')
        assert hive._get_pr_info(repo, 'fix/x')['state'] == 'merged'
        assert env.calls() == [
            ['fj', 'pr', 'list', '--head', 'fix/x', '--state', 'all',
             '--limit', '5', '--json']]

    def test_pr_check_malformed_config_fails_without_running_gh(self, env):
        """git reads the same broken file for the origin remote, and fails
        there first: the lookup still fails with git's text, never "no PR"."""
        repo = env.repo('git@github.com:someorg/widget.git')
        env.write_config('[gh-org "someorg"\n\tcommand = ghsomeorg\n')
        result = hive._get_pr_info(repo, 'feat/thing')
        assert result['state'] == 'error'
        assert result['error'].startswith('fatal: bad config line ')
        assert env.calls() == []

    def test_pr_check_gh_org_read_error_fails_without_running_gh(
            self, env, monkeypatch):
        """The gh-org read failing on its own carries its text too."""
        env.write_config('[gh-org "someorg"]\n\tcommand = ghsomeorg\n')
        repo = env.repo('git@github.com:someorg/widget.git')
        monkeypatch.setattr(hive, '_gh_org_config',
                            ({}, 'fatal: unable to access /cfg: denied'))
        assert hive._get_pr_info(repo, 'feat/thing') == {
            'state': 'error',
            'error': 'gh-org config: fatal: unable to access /cfg: denied'}
        assert env.calls() == []

    def test_pr_check_unresolved_ssh_host_still_runs_fj(
            self, env, monkeypatch):
        monkeypatch.setattr(hive, '_SSH_RESOLVE_TIMEOUT', 0.2)
        monkeypatch.setenv('FAKE_SSH_SLEEP', '5')
        monkeypatch.setenv('FAKE_STDOUT_FJ', json.dumps([
            {'number': 3, 'title': 'fix', 'state': 'closed', 'merged': True}]))
        repo = env.repo('ssh://git@forgejo.example/acme/widget.git')
        assert hive._get_pr_info(repo, 'feat/thing')['state'] == 'merged'
        assert env.programs() == ['ssh', 'fj']

    def test_pr_check_unparsable_origin_is_a_failed_lookup(self, env):
        repo = env.repo('ssh://git@[host/someorg/widget')
        assert hive._get_pr_info(repo, 'feat/thing') == {
            'state': 'error',
            'error': 'cannot tell the forge from the origin remote'}
        assert env.calls() == []

    def test_pr_check_missing_program_is_a_failed_lookup(self, env):
        env.write_config('[gh-org "someorg"]\n\tcommand = ghnotinstalled\n')
        repo = env.repo('git@github.com:someorg/widget.git')
        result = hive._get_pr_info(repo, 'feat/thing')
        assert result['state'] == 'error'
        assert result['error'].startswith('ghnotinstalled: ')
        assert env.calls() == []

    def test_pr_check_program_failure_shows_its_message(self, env,
                                                        monkeypatch):
        env.write_config('[gh-org "someorg"]\n\tcommand = ghsomeorg\n')
        monkeypatch.setenv('FAKE_RC_GHSOMEORG', '1')
        monkeypatch.setenv('FAKE_STDOUT_GHSOMEORG', '')
        repo = env.repo('git@github.com:someorg/widget.git')
        assert hive._get_pr_info(repo, 'feat/thing') == {
            'state': 'error', 'error': 'ghsomeorg exited 1'}

    def test_pairs_lookup_runs_the_owners_program_through_an_alias(
            self, env):
        env.write_config('[gh-org "someorg"]\n\tcommand = ghsomeorg\n')
        repo = env.repo('git@github-someorg:someorg/widget.git')
        result = hive._lookup_turn_pr(
            repo, ('git@github-someorg:someorg/widget', 'feat/thing'),
            ('a' * 40,), time.monotonic() + 30)
        assert result == {'state': 'none'}
        assert env.programs() == ['ssh', 'ghsomeorg', 'ghsomeorg']
        open_list, terminal_list = env.calls()[1:]
        assert open_list[1:6] == ['pr', 'list', '--head', 'feat/thing',
                                  '--state']
        assert terminal_list[-2:] == ['--search', 'sort:updated-desc']

    def test_pairs_lookup_malformed_config_is_unknown_with_gits_text(
            self, env):
        repo = env.repo('git@github.com:someorg/widget.git')
        env.write_config('[gh-org "someorg"\n')
        result = hive._lookup_turn_pr(
            repo, ('git@github.com:someorg/widget', 'feat/thing'),
            ('a' * 40,), time.monotonic() + 30)
        assert result['state'] == 'unknown'
        assert result['reason'].startswith(
            'gh-org config: fatal: bad config line ')
        assert result['_cacheable'] is False
        assert env.calls() == []

    def test_pr_check_forge_host_alias_runs_configured_gh_program(
            self, env, monkeypatch):
        env.write_config('[forge-host "forge.example.com"]\n'
                         '\tcommand = myforge\n')
        repo = env.repo('ssh://git@forge-alias/acme/widget.git')
        monkeypatch.setenv('FAKE_STDOUT_MYFORGE', json.dumps([
            _gh_pr(12, 'MERGED', env.tip(repo), title='feat: forge')]))
        assert hive._get_pr_info(repo, 'feat/thing') == {
            'number': 12, 'title': 'feat: forge', 'state': 'merged'}
        assert env.calls() == [
            ['ssh', '-G', '--', 'forge-alias'], ['myforge', *_GH_LIST]]

    def test_pr_check_forge_host_fj_dialect_runs_configured_fj_program(
            self, env, monkeypatch):
        env.write_config(
            '[forge-host "forge.example.com"]\n'
            '\tcommand = myfj\n'
            '\tdialect = fj\n')
        repo = env.repo('https://forge.example.com/acme/widget.git', 'fix/x')
        monkeypatch.setenv('FAKE_STDOUT_MYFJ', json.dumps([
            {'number': 4, 'title': 'fix', 'state': 'open', 'merged': False}]))
        assert hive._get_pr_info(repo, 'fix/x') == {
            'number': 4, 'title': 'fix', 'state': 'open'}
        assert env.calls() == [
            ['myfj', 'pr', 'list', '--head', 'fix/x', '--state', 'all',
             '--limit', '5', '--json']]

    def test_pairs_lookup_forge_host_alias_runs_configured_program(self, env):
        env.write_config('[forge-host "forge.example.com"]\n'
                         '\tcommand = myforge\n')
        repo = env.repo('ssh://git@forge-alias/acme/widget.git')
        result = hive._lookup_turn_pr(
            repo, ('ssh://git@forge-alias/acme/widget', 'feat/thing'),
            ('a' * 40,), time.monotonic() + 30)
        assert result == {'state': 'none'}
        assert env.programs() == ['ssh', 'myforge', 'myforge']

    def test_issues_runs_forge_host_github_and_forgejo_programs(
            self, env, monkeypatch):
        env.write_config(
            '[gh-org "someorg"]\n\tcommand = ghsomeorg\n'
            '[forge-host "forge.example.com"]\n\tcommand = myforge\n')
        gh_repo = env.repo('git@github-someorg:someorg/widget.git')
        custom_repo = env.repo('ssh://git@forge-alias/acme/widget.git')
        fj_repo = env.repo('https://git.example.com/acme/widget.git')
        monkeypatch.setenv('FAKE_STDOUT_GHSOMEORG',
                           json.dumps([{'number': 1, 'title': 'GH'}]))
        monkeypatch.setenv('FAKE_STDOUT_MYFORGE',
                           json.dumps([{'number': 2, 'title': 'Custom'}]))
        monkeypatch.setenv('FAKE_STDOUT_FJ',
                           json.dumps([{'number': 3, 'title': 'FJ'}]))
        assert hive._get_issues(gh_repo) == [{'number': 1, 'title': 'GH'}]
        assert hive._get_issues(custom_repo) == [{'number': 2, 'title': 'Custom'}]
        assert hive._get_issues(fj_repo) == [{'number': 3, 'title': 'FJ'}]
        assert env.calls() == [
            ['ssh', '-G', '--', 'github-someorg'],
            ['ghsomeorg', 'issue', 'list', '--state', 'open', '--limit', '100',
             '--json', 'number,title'],
            ['ssh', '-G', '--', 'forge-alias'],
            ['myforge', 'issue', 'list', '--state', 'open', '--limit', '100',
             '--json', 'number,title'],
            ['fj', 'issue', 'list', '--state', 'open', '--json'],
        ]

    def test_issues_custom_fj_dialect_and_config_error_fail_closed(
            self, env, monkeypatch):
        env.write_config(
            '[forge-host "forge.example.com"]\n'
            '\tcommand = myfj\n'
            '\tdialect = fj\n'
            '[forge-host "bad.example.com"]\n'
            '\tdialect = nope\n')
        fj_custom = env.repo('https://forge.example.com/acme/widget.git')
        bad_repo = env.repo('https://bad.example.com/acme/widget.git')
        monkeypatch.setenv('FAKE_STDOUT_MYFJ',
                           json.dumps([{'number': 9, 'title': 'Custom FJ'}]))
        assert hive._get_issues(fj_custom) == [{'number': 9, 'title': 'Custom FJ'}]
        assert hive._get_issues(bad_repo) is None
        assert env.calls() == [
            ['myfj', 'issue', 'list', '--state', 'open', '--json']]


class TestParseForgeHostConfig:
    def test_parses_host_and_owner_entries(self):
        raw = (
            'forge-host.Forge.Example.Com.command\n  myforge \0'
            'forge-host.forge.example.com.dialect\nGH\0'
            'forge-host.forge.example.com/Acme.command\nmyforgeacme\0'
            'forge-host.forge.example.com.other\nignored\0'
            'forge-host./acme.command\nignored\0'
            'forge-host.forge.example.com/.command\nignored\0'
            'forge-host.forge.example.com/a/b.command\nignored\0'
            'forge-host.forge.example.com.command\n   \0'
        )
        assert hive._parse_forge_host_config(raw) == {
            'forge.example.com': {'command': 'myforge', 'dialect': 'gh'},
            'forge.example.com/acme': {'command': 'myforgeacme'},
        }

    def test_newline_in_value_stays_one_value(self, env):
        env.write_config(
            '[forge-host "forge.example.com"]\n'
            '\tcommand = "myforge\\nforge-host.evil.example.command bad"\n')
        assert hive._read_forge_host_config() == (
            {'forge.example.com': {
                'command': 'myforge\nforge-host.evil.example.command bad'}},
            None)

    def test_real_git_blank_and_valueless_entries(self, env):
        env.write_config(
            '[forge-host "forge.example.com"]\n'
            '\tcommand = myforge\n'
            '\tcommand =\n'
            '\tcommand\n'
            '\tcommand = "   "\n')
        assert hive._read_forge_host_config() == (
            {'forge.example.com': {'command': 'myforge'}}, None)

    def test_forge_host_config_is_read_once_per_invocation(
            self, env, monkeypatch):
        env.write_config('[forge-host "forge.example.com"]\n'
                         '\tcommand = myforge\n')
        real = hive._read_forge_host_config
        reads = []
        monkeypatch.setattr(hive, '_read_forge_host_config',
                            lambda: reads.append(1) or real())
        for host in ('forge.example.com', 'other.example.com',
                     'forge.example.com'):
            hive._forge_host_cli(host, 'acme')
        assert len(reads) == 1

    def test_forge_host_error_is_also_read_once(self, env, monkeypatch):
        env.write_config('[forge-host "forge.example.com"\n')
        real = hive._read_forge_host_config
        reads = []
        monkeypatch.setattr(hive, '_read_forge_host_config',
                            lambda: reads.append(1) or real())
        for _ in range(3):
            with pytest.raises(hive._PrCliError):
                hive._forge_host_cli('forge.example.com', 'acme')
        assert len(reads) == 1

    def test_entry_in_included_file_counts(self, env):
        (env.tmp / 'forges.inc').write_text(
            '[forge-host "forge.example.com"]\n\tcommand = myforge\n')
        env.write_config('[include]\n\tpath = forges.inc\n')
        assert hive._read_forge_host_config() == (
            {'forge.example.com': {'command': 'myforge'}}, None)

    def test_hive_and_ci_popup_forge_host_cli_parity(self, env, monkeypatch):
        import importlib
        popup = importlib.import_module('hive-ci-popup')
        monkeypatch.setattr(popup, '_gh_org_config', None)
        monkeypatch.setattr(popup, '_forge_host_config', None)
        monkeypatch.setattr(popup, '_ssh_hostnames', {})
        monkeypatch.setattr(popup, '_ssh_host_locks', {})
        env.write_config(
            '[gh-org "someorg"]\n\tcommand = ghsomeorg\n'
            '[forge-host "forge.example.com"]\n\tcommand = myforge\n'
            '[forge-host "forge.example.com/legacy"]\n\tdialect = fj\n'
            '[forge-host "forge.example.com/acme"]\n\tcommand = myforgeacme\n')
        for remote in (
            'git@github-someorg:someorg/widget.git',
            'https://github.com/other/widget.git',
            'ssh://git@forge-alias/acme/widget.git',
            'ssh://git@forge-alias/legacy/widget.git',
            'ssh://git@forge-alias/other/widget.git',
            'https://git.example.com/acme/widget.git',
        ):
            assert hive._pr_cli_for_remote(remote) == popup._forge_cli_for_remote(remote)


# --- pr-check --clean trusts only this repository's PR at the local tip ----


class TestCleanOnlyTrustsThisRepositorysPrAtTheTip:
    """`gh pr list --head <branch>` also lists forks' PRs from a branch of the
    same name. Only a PR from this repository whose head is the local branch
    tip may mark the branch merged or closed, which --clean deletes."""

    def _run(self, env, monkeypatch, prs_for):
        env.write_config('[gh-org "someorg"]\n\tcommand = ghsomeorg\n')
        repo = env.repo('git@github.com:someorg/widget.git')
        tip = env.tip(repo)
        monkeypatch.setenv('FAKE_STDOUT_GHSOMEORG', json.dumps(prs_for(tip)))
        clean = MagicMock(return_value={'success': True, 'error': None})
        monkeypatch.setattr(hive, '_clean_pr_branch', clean)
        info = hive._get_pr_info(repo, 'feat/thing')
        hive._pr_check_single_hive(env.hive, clean=True)
        return repo, info, clean

    def test_fork_pr_with_the_same_branch_name_is_not_ours(
            self, env, monkeypatch, capsys):
        repo, info, clean = self._run(env, monkeypatch, lambda tip: [
            _gh_pr(9, 'MERGED', tip, cross=True)])
        assert info is None
        clean.assert_not_called()
        out = capsys.readouterr().out
        assert 'feat/thing (no PR)' in out
        assert 'Nothing to clean' in out
        assert env.calls()[-1] == ['ghsomeorg', *_GH_LIST]

    @pytest.mark.parametrize('cross', [None, 'false'])
    def test_pr_without_a_clear_same_repo_flag_is_not_ours(
            self, env, monkeypatch, cross):
        repo, info, clean = self._run(env, monkeypatch, lambda tip: [
            _gh_pr(9, 'CLOSED', tip, cross=cross)])
        assert info is None
        clean.assert_not_called()

    def test_our_pr_whose_head_is_not_the_local_tip_is_not_cleaned(
            self, env, monkeypatch, capsys):
        repo, info, clean = self._run(env, monkeypatch, lambda tip: [
            _gh_pr(7, 'MERGED', 'f' * 40)])
        assert info == {'number': 7, 'title': 'PR 7', 'state': 'not-at-tip',
                        'pr_state': 'merged'}
        clean.assert_not_called()
        out = capsys.readouterr().out
        assert 'feat/thing (#7 merged at another commit)' in out
        assert 'Nothing to clean' in out

    @pytest.mark.parametrize(('state', 'expected'), [
        ('MERGED', 'merged'), ('CLOSED', 'closed')])
    def test_our_pr_at_the_local_tip_is_cleaned(
            self, env, monkeypatch, state, expected):
        repo, info, clean = self._run(env, monkeypatch, lambda tip: [
            _gh_pr(9, 'MERGED', tip, cross=True),
            _gh_pr(8, 'CLOSED', 'e' * 40),
            _gh_pr(7, state, tip)])
        assert info == {'number': 7, 'title': 'PR 7', 'state': expected}
        clean.assert_called_once_with(repo, 'feat/thing')

    def test_a_forks_open_pr_does_not_make_ours_open(self, env, monkeypatch):
        repo, info, clean = self._run(env, monkeypatch, lambda tip: [
            _gh_pr(9, 'OPEN', 'd' * 40, cross=True),
            _gh_pr(7, 'MERGED', tip)])
        assert info['state'] == 'merged'
        clean.assert_called_once_with(repo, 'feat/thing')

    def test_our_open_pr_still_wins_and_is_kept(self, env, monkeypatch):
        repo, info, clean = self._run(env, monkeypatch, lambda tip: [
            _gh_pr(8, 'MERGED', tip), _gh_pr(10, 'OPEN', 'd' * 40)])
        assert info == {'number': 10, 'title': 'PR 10', 'state': 'open'}
        clean.assert_not_called()

    def test_a_full_page_of_fork_prs_is_a_failed_lookup(self, env,
                                                       monkeypatch, capsys):
        repo, info, clean = self._run(env, monkeypatch, lambda tip: [
            _gh_pr(n, 'MERGED', tip, cross=True) for n in range(30)])
        assert info == {
            'state': 'error',
            'error': 'the newest 30 PRs for feat/thing are all from forks'}
        clean.assert_not_called()

    def test_our_pr_in_an_unknown_state_is_a_failed_lookup(self, env,
                                                          monkeypatch):
        repo, info, clean = self._run(env, monkeypatch, lambda tip: [
            _gh_pr(7, 'DRAFTED', tip)])
        assert info['state'] == 'error'
        assert "unknown state: 'DRAFTED'" in info['error']
        clean.assert_not_called()

    def test_unreadable_local_tip_is_a_failed_lookup(self, env, monkeypatch):
        env.write_config('[gh-org "someorg"]\n\tcommand = ghsomeorg\n')
        repo = env.repo('git@github.com:someorg/widget.git')
        assert hive._get_pr_info(repo, 'feat/gone') == {
            'state': 'error', 'error': 'cannot read the tip of feat/gone'}
        assert env.calls() == []
