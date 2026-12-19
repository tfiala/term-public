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
import time
from pathlib import Path

import pytest

_SCRIPTS_DIR = Path(__file__).resolve().parents[1] / 'scripts'
sys.path.insert(0, str(_SCRIPTS_DIR))
import hive


# A fake program: logs its name and argv as one JSON line, then answers.
# `ssh -G` resolves one alias to github.com; a PR CLI prints FAKE_STDOUT and
# exits FAKE_RC, both read from the environment of the test.
_FAKE = '''#!{python}
import json, os, sys
name = os.path.basename(sys.argv[0])
with open({log!r}, 'a') as log:
    log.write(json.dumps([name] + sys.argv[1:]) + '\\n')
if name == 'ssh':
    host = sys.argv[-1]
    print('user git')
    print('hostname ' + ('github.com' if host == 'github-someorg' else host))
    sys.exit(0)
sys.stdout.write(os.environ.get('FAKE_STDOUT_' + name.upper(), '[]'))
sys.exit(int(os.environ.get('FAKE_RC_' + name.upper(), '0')))
'''


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Isolated global git config, fake programs first on PATH, fresh caches."""
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    log = tmp_path / 'calls.jsonl'
    for name in ('ssh', 'gh', 'fj', 'ghsomeorg'):
        program = bin_dir / name
        program.write_text(_FAKE.format(python=sys.executable, log=str(log)))
        program.chmod(0o755)
    config = tmp_path / 'gitconfig'
    monkeypatch.setenv('GIT_CONFIG_GLOBAL', str(config))
    monkeypatch.setenv('GIT_CONFIG_NOSYSTEM', '1')
    monkeypatch.setenv('PATH', f'{bin_dir}{os.pathsep}{os.environ["PATH"]}')
    monkeypatch.setattr(hive, '_gh_org_config', None)
    monkeypatch.setattr(hive, '_ssh_hostnames', {})

    class Env:
        def __init__(self):
            self.config = config
            self.tmp = tmp_path

        def write_config(self, text: str) -> None:
            config.write_text(text)

        def calls(self) -> list[list[str]]:
            if not log.exists():
                return []
            return [json.loads(line) for line in log.read_text().splitlines()]

        def programs(self) -> list[str]:
            return [call[0] for call in self.calls()]

        def repo(self, remote: str) -> Path:
            path = tmp_path / f'repo-{len(list(tmp_path.glob("repo-*")))}'
            subprocess.run(['git', 'init', '-q', str(path)], check=True)
            subprocess.run(['git', '-C', str(path), 'remote', 'add', 'origin',
                            remote], check=True)
            return path

    return Env()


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

    def test_key_without_a_value_maps_to_empty(self):
        assert hive._parse_gh_org_commands('gh-org.someorg.command\0') == {
            'someorg': ''}

    def test_value_is_kept_verbatim(self):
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


def _raise(exc):
    def run(*_args, **_kwargs):
        raise exc
    return run


class TestGhOrgCommand:
    def test_owner_without_entry_uses_plain_gh(self, env):
        env.write_config('[gh-org "someorg"]\n\tcommand = ghsomeorg\n')
        assert hive._gh_org_command('otherowner') == 'gh'
        assert hive._gh_org_command('') == 'gh'

    def test_owner_matches_without_regard_to_case(self, env):
        env.write_config('[gh-org "SomeOrg"]\n\tcommand = ghsomeorg\n')
        assert hive._gh_org_command('someorg') == 'ghsomeorg'
        assert hive._gh_org_command('SOMEORG') == 'ghsomeorg'

    @pytest.mark.parametrize('entry', ['\tcommand\n', '\tcommand =\n'])
    def test_empty_entry_fails_instead_of_using_plain_gh(self, env, entry):
        env.write_config(f'[gh-org "someorg"]\n{entry}')
        with pytest.raises(hive._PrCliError, match='is empty'):
            hive._gh_org_command('someorg')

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
    ])
    def test_host_and_owner(self, remote, expected):
        assert hive._remote_host_owner(remote) == expected

    @pytest.mark.parametrize(('remote', 'github'), [
        ('git@github-someorg:someorg/widget', True),
        ('ssh://git@github-someorg/someorg/widget', True),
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

    def test_ssh_failure_leaves_the_host_as_is(self, monkeypatch):
        monkeypatch.setattr(hive, '_ssh_hostnames', {})
        monkeypatch.setattr(hive.subprocess, 'run',
                            _raise(subprocess.TimeoutExpired('ssh', 1)))
        assert hive._ssh_hostname('github-someorg') == 'github-someorg'


class TestPrCliForRemote:
    def test_alias_remote_uses_its_owners_program(self, env):
        env.write_config('[gh-org "someorg"]\n\tcommand = ghsomeorg\n')
        assert hive._pr_cli_for_remote(
            'git@github-someorg:SomeOrg/widget') == ('gh', 'ghsomeorg')

    def test_forgejo_remote_uses_fj_without_reading_config(
            self, env, monkeypatch):
        monkeypatch.setattr(hive, '_read_gh_org_config', _raise(AssertionError))
        assert hive._pr_cli_for_remote(
            'https://git.example.com/acme/widget') == ('fj', 'fj')

    def test_malformed_config_fails_github_but_not_forgejo(self, env):
        env.write_config('[gh-org "someorg"\n')
        with pytest.raises(hive._PrCliError, match='bad config line'):
            hive._pr_cli_for_remote('https://github.com/otherowner/widget')
        assert hive._pr_cli_for_remote(
            'https://git.example.com/acme/widget') == ('fj', 'fj')


# --- whole lookups through the fake programs ----------------------------------


class TestLookupsRunTheChosenProgram:
    MERGED = json.dumps([{'number': 7, 'title': 'feat: thing',
                          'state': 'MERGED'}])

    def test_pr_check_runs_the_owners_program_through_an_alias(
            self, env, monkeypatch):
        env.write_config('[gh-org "someorg"]\n\tcommand = ghsomeorg\n')
        monkeypatch.setenv('FAKE_STDOUT_GHSOMEORG', self.MERGED)
        repo = env.repo('git@github-someorg:SomeOrg/widget.git')
        assert hive._get_pr_info(repo, 'feat/thing') == {
            'number': 7, 'title': 'feat: thing', 'state': 'merged'}
        assert env.calls() == [
            ['ssh', '-G', '--', 'github-someorg'],
            ['ghsomeorg', 'pr', 'list', '--head', 'feat/thing',
             '--state', 'all', '--limit', '5',
             '--json', 'number,title,state'],
        ]

    def test_pr_check_owner_without_entry_runs_plain_gh(self, env,
                                                        monkeypatch):
        env.write_config('[gh-org "someorg"]\n\tcommand = ghsomeorg\n')
        monkeypatch.setenv('FAKE_STDOUT_GH', self.MERGED)
        repo = env.repo('https://github.com/otherowner/widget.git')
        assert hive._get_pr_info(repo, 'feat/thing')['state'] == 'merged'
        assert env.programs() == ['gh']

    def test_pr_check_forgejo_remote_runs_fj(self, env, monkeypatch):
        env.write_config('[gh-org "acme"]\n\tcommand = ghsomeorg\n')
        monkeypatch.setenv('FAKE_STDOUT_FJ', json.dumps([
            {'number': 3, 'title': 'fix', 'state': 'closed', 'merged': True}]))
        repo = env.repo('https://git.example.com/acme/widget.git')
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
