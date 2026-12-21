#!/usr/bin/env python3
"""Tests for hive-ci-popup.py."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest import mock

import pytest

# Import the module under test
_SCRIPTS_DIR = Path(__file__).resolve().parent.parent / 'scripts'
sys.path.insert(0, str(_SCRIPTS_DIR))
import importlib
hive_ci_popup = importlib.import_module('hive-ci-popup')


class TestStatusIcon:
    """Tests for STATUS_ICON mapping."""

    def test_has_all_statuses(self) -> None:
        """STATUS_ICON should have all expected statuses."""
        expected = {'success', 'failure', 'running', 'waiting', 'cancelled', 'skipped'}
        assert expected <= set(hive_ci_popup.STATUS_ICON.keys())

    def test_icons_contain_ansi(self) -> None:
        """Icons should contain ANSI color codes."""
        for status, icon in hive_ci_popup.STATUS_ICON.items():
            assert '\033[' in icon, f"Icon for {status} should have ANSI codes"


class TestFindHiveRoot:
    """Tests for _find_hive_root()."""

    def test_returns_none_outside_git(self, tmp_path: Path, monkeypatch) -> None:
        """Returns None when not in a git repo."""
        monkeypatch.chdir(tmp_path)

        def mock_git(*args, cwd=None):
            return None

        monkeypatch.setattr(hive_ci_popup, '_git', mock_git)
        assert hive_ci_popup._find_hive_root() is None

    def test_returns_parent_of_git_root(self, tmp_path: Path, monkeypatch) -> None:
        """Returns parent of git root when inside a repo."""
        hive = tmp_path / 'hive'
        repo = hive / 'repo'
        repo.mkdir(parents=True)
        (repo / '.git').mkdir()

        def mock_git(*args, cwd=None):
            if args == ('rev-parse', '--show-toplevel'):
                return str(repo)
            return None

        monkeypatch.setattr(hive_ci_popup, '_git', mock_git)

        result = hive_ci_popup._find_hive_root()
        assert result == hive


class TestDiscoverWorkspaces:
    """Tests for _discover_workspaces()."""

    def test_finds_git_directories(self, tmp_path: Path) -> None:
        """Finds directories with .git subdirectory."""
        hive = tmp_path / 'hive'
        hive.mkdir()

        # Git repos
        repo1 = hive / 'repo-1'
        repo1.mkdir()
        (repo1 / '.git').mkdir()

        repo2 = hive / 'repo-2'
        repo2.mkdir()
        (repo2 / '.git').mkdir()

        # Non-git directory
        other = hive / 'not-a-repo'
        other.mkdir()

        result = hive_ci_popup._discover_workspaces(hive)

        assert len(result) == 2
        assert repo1 in result
        assert repo2 in result

    def test_returns_empty_for_nonexistent(self, tmp_path: Path) -> None:
        """Returns empty list for nonexistent directory."""
        result = hive_ci_popup._discover_workspaces(tmp_path / 'nonexistent')
        assert result == []


class TestParseForejoRemote:
    """Tests for _parse_forgejo_remote()."""

    def test_parses_https_url(self) -> None:
        """Parses HTTPS remote URL."""
        url = 'https://git.example.com/acme/widget.git'
        result = hive_ci_popup._parse_forgejo_remote(url)

        assert result is not None
        base, owner, repo = result
        assert base == 'https://git.example.com'
        assert owner == 'acme'
        assert repo == 'widget'

    def test_parses_ssh_url(self) -> None:
        """Parses SCP-style SSH URL."""
        url = 'git@git.example.com:acme/widget.git'
        result = hive_ci_popup._parse_forgejo_remote(url)

        assert result is not None
        base, owner, repo = result
        assert base == 'https://git.example.com'
        assert owner == 'acme'
        assert repo == 'widget'

    def test_parses_url_with_port(self) -> None:
        """Parses URL with port number."""
        url = 'http://git.example.com:3000/org/repo.git'
        result = hive_ci_popup._parse_forgejo_remote(url)

        assert result is not None
        base, owner, repo = result
        assert base == 'http://git.example.com:3000'
        assert owner == 'org'
        assert repo == 'repo'

    def test_returns_none_for_invalid(self) -> None:
        """Returns None for invalid URL."""
        url = 'not-a-valid-url'
        result = hive_ci_popup._parse_forgejo_remote(url)
        assert result is None

    def test_returns_none_for_local_path(self) -> None:
        """Local filesystem remotes are not Forgejo repos — must return None,
        not a bogus '://None' base that later crashes credential lookup."""
        for url in ('/tmp/repo.git', '../repo.git', 'file:///tmp/repo.git',
                    '/srv/git/weird:repo.git'):
            assert hive_ci_popup._parse_forgejo_remote(url) is None, url


class TestParseTime:
    """Tests for _parse_time() — PT must be DST-aware (review finding)."""

    def test_summer_timestamp_uses_pdt(self) -> None:
        # July → Pacific Daylight Time (UTC-7): 12:00Z → 05:00.
        assert hive_ci_popup._parse_time('2026-07-01T12:00:00Z') == '05:00'

    def test_winter_timestamp_uses_pst(self) -> None:
        # January → Pacific Standard Time (UTC-8): 12:00Z → 04:00.
        assert hive_ci_popup._parse_time('2026-01-01T12:00:00Z') == '04:00'

    def test_empty_string_returns_empty(self) -> None:
        assert hive_ci_popup._parse_time('') == ''


class TestDiscoverRepos:
    """Tests for _discover_repos()."""

    def test_deduplicates_by_identity(self, tmp_path: Path, monkeypatch) -> None:
        """Deduplicates repos by owner/repo identity."""
        hive = tmp_path / 'hive'
        hive.mkdir()

        # Create two workspaces pointing to the same repo
        for name in ['repo-1', 'repo-2']:
            ws = hive / name
            ws.mkdir()
            (ws / '.git').mkdir()

        def mock_git(*args, cwd=None):
            if args == ('remote', 'get-url', 'origin'):
                return 'https://git.example.com/org/same-repo.git'
            return None

        monkeypatch.setattr(hive_ci_popup, '_git', mock_git)

        result = hive_ci_popup._discover_repos(hive)

        # Should only have one entry despite two workspaces
        assert len(result) == 1
        assert result[0] == ('https://git.example.com', 'org', 'same-repo')

    def test_includes_multiple_distinct_repos(self, tmp_path: Path, monkeypatch) -> None:
        """Includes multiple distinct repos."""
        hive = tmp_path / 'hive'
        hive.mkdir()

        workspaces = []
        for name in ['repo-1', 'repo-2']:
            ws = hive / name
            ws.mkdir()
            (ws / '.git').mkdir()
            workspaces.append(ws)

        remote_map = {
            str(workspaces[0]): 'https://git.example.com/org/repo-a.git',
            str(workspaces[1]): 'https://git.example.com/org/repo-b.git',
        }

        def mock_git(*args, cwd=None):
            if args == ('remote', 'get-url', 'origin') and cwd:
                return remote_map.get(str(cwd))
            return None

        monkeypatch.setattr(hive_ci_popup, '_git', mock_git)

        result = hive_ci_popup._discover_repos(hive)

        assert len(result) == 2


class TestGetTokenFromCredentials:
    """Tests for _get_token_from_credentials()."""

    def test_reads_from_git_credentials(self, tmp_path: Path, monkeypatch) -> None:
        """Reads token from ~/.git-credentials."""
        creds = tmp_path / '.git-credentials'
        creds.write_text('https://user:mytoken123@git.example.com\n')
        monkeypatch.setattr(Path, 'home', lambda: tmp_path)

        token = hive_ci_popup._get_token_from_credentials(
            'https://git.example.com')
        assert token == 'mytoken123'

    def test_returns_none_when_no_match(self, tmp_path: Path, monkeypatch) -> None:
        """Returns None when no matching credential."""
        creds = tmp_path / '.git-credentials'
        creds.write_text('https://user:tok@other.host.io\n')
        monkeypatch.setattr(Path, 'home', lambda: tmp_path)

        token = hive_ci_popup._get_token_from_credentials(
            'https://git.example.com')
        assert token is None


class TestApiGet:
    """Tests for _api_get() error handling — opt-in 404 suppression."""

    def _http_error(self, code):
        from urllib.error import HTTPError
        return HTTPError('http://x', code, 'Not Found', {}, None)

    def test_404_prints_by_default(self, monkeypatch, capsys):
        """By default a 404 is treated like any other HTTP error — it could
        mean renamed repo / wrong remote / missing endpoint and must surface."""
        monkeypatch.setattr(hive_ci_popup, 'urlopen',
                            mock.MagicMock(side_effect=self._http_error(404)))
        result = hive_ci_popup._api_get('https://x', 'tok', '/repos/o/r/actions/runs')
        assert result == []
        assert 'API error' in capsys.readouterr().out

    def test_404_silenced_when_opted_in(self, monkeypatch, capsys):
        """With silence_404=True (used by _get_pr_state), 404 is treated as
        'no data at that index' and must not print to the popup."""
        monkeypatch.setattr(hive_ci_popup, 'urlopen',
                            mock.MagicMock(side_effect=self._http_error(404)))
        result = hive_ci_popup._api_get('https://x', 'tok', '/pulls/9999',
                                        silence_404=True)
        assert result == []
        assert capsys.readouterr().out == ''

    def test_silence_404_still_reports_other_http_errors(self, monkeypatch, capsys):
        """silence_404 must NOT silence 500 (or other non-404 HTTP errors)."""
        monkeypatch.setattr(hive_ci_popup, 'urlopen',
                            mock.MagicMock(side_effect=self._http_error(500)))
        result = hive_ci_popup._api_get('https://x', 'tok', '/pulls/1',
                                        silence_404=True)
        assert result == []
        assert 'API error' in capsys.readouterr().out

    def test_prints_non_404_http_errors(self, monkeypatch, capsys):
        """A 500 (or other non-404 HTTP error) is genuine and is reported."""
        monkeypatch.setattr(hive_ci_popup, 'urlopen',
                            mock.MagicMock(side_effect=self._http_error(500)))
        result = hive_ci_popup._api_get('https://x', 'tok', '/pulls/1')
        assert result == []
        assert 'API error' in capsys.readouterr().out

    def test_prints_network_errors(self, monkeypatch, capsys):
        """A non-HTTP exception (timeout / DNS / connection) is reported."""
        from urllib.error import URLError
        monkeypatch.setattr(hive_ci_popup, 'urlopen',
                            mock.MagicMock(side_effect=URLError('refused')))
        result = hive_ci_popup._api_get('https://x', 'tok', '/anything')
        assert result == []
        assert 'API error' in capsys.readouterr().out


class TestGetPrState:
    """Tests for _get_pr_state() — passes silence_404=True to _api_get."""

    def test_passes_silence_404_true(self, monkeypatch):
        captured = {}

        def fake_api_get(base_url, token, path, silence_404=False):
            captured['path'] = path
            captured['silence_404'] = silence_404
            return {}

        monkeypatch.setattr(hive_ci_popup, '_api_get', fake_api_get)
        hive_ci_popup._get_pr_state('https://x', 'o', 'r', 'tok', 9999)
        assert captured['silence_404'] is True
        assert captured['path'] == '/repos/o/r/pulls/9999'


class TestGetRuns:
    """Tests for _get_runs() — must NOT silence 404 (a real fetch failure)."""

    def test_does_not_silence_404(self, monkeypatch):
        captured = {}

        def fake_api_get(base_url, token, path, silence_404=False):
            captured['silence_404'] = silence_404
            return {'workflow_runs': []}

        monkeypatch.setattr(hive_ci_popup, '_api_get', fake_api_get)
        hive_ci_popup._get_runs('https://x', 'o', 'r', 'tok')
        # _get_runs must rely on the default (False) so a missing/renamed
        # repo surfaces as an API error rather than "No recent runs".
        assert captured['silence_404'] is False


class TestVisLen:
    """Tests for _vis_len()."""

    def test_excludes_ansi_codes(self) -> None:
        """Excludes ANSI escape codes from length."""
        plain = 'hello'
        colored = '\033[32mhello\033[0m'

        assert hive_ci_popup._vis_len(plain) == 5
        assert hive_ci_popup._vis_len(colored) == 5

    def test_handles_multiple_codes(self) -> None:
        """Handles multiple ANSI codes."""
        text = '\033[1m\033[32mhello\033[0m \033[34mworld\033[0m'
        assert hive_ci_popup._vis_len(text) == 11  # "hello world"


class TestWfShort:
    """Tests for _wf_short()."""

    def test_abbreviates_known_workflows(self) -> None:
        """Abbreviates known workflow names."""
        assert hive_ci_popup._wf_short('ci.yml') == 'ci'
        assert hive_ci_popup._wf_short('lint.yaml') == 'lint'
        assert hive_ci_popup._wf_short('deploy.yml') == 'deploy'

    def test_strips_extension_for_unknown(self) -> None:
        """Strips extension for unknown workflows."""
        assert hive_ci_popup._wf_short('custom-workflow.yml') == 'custom-workflow'
        assert hive_ci_popup._wf_short('my-task.yaml') == 'my-task'


class TestNormalizeBranch:
    """Tests for _normalize_branch()."""

    def test_formats_pr_reference(self) -> None:
        """Formats PR reference with 'PR ' prefix."""
        assert hive_ci_popup._normalize_branch('#57', 'ci.yml') == 'PR #57'

    def test_truncates_sha(self) -> None:
        """Truncates full SHA to 7 characters."""
        sha = 'abcdef1234567890abcdef1234567890abcdef12'
        result = hive_ci_popup._normalize_branch(sha, 'ci.yml')
        assert result == 'abcdef1'

    def test_passes_through_branch_names(self) -> None:
        """Passes through regular branch names."""
        assert hive_ci_popup._normalize_branch('main', 'ci.yml') == 'main'
        assert hive_ci_popup._normalize_branch('feat/foo', 'ci.yml') == 'feat/foo'


class TestExtractPrNumber:
    """Tests for _extract_pr_number()."""

    def test_extracts_pr_number(self) -> None:
        """Extracts PR number from 'PR #N' format."""
        assert hive_ci_popup._extract_pr_number('PR #57') == 57
        assert hive_ci_popup._extract_pr_number('PR #123') == 123

    def test_returns_none_for_branches(self) -> None:
        """Returns None for non-PR branches."""
        assert hive_ci_popup._extract_pr_number('main') is None
        assert hive_ci_popup._extract_pr_number('feat/foo') is None


class TestBuildBranchGroups:
    """Tests for _build_branch_groups()."""

    def test_groups_by_branch(self) -> None:
        """Groups runs by branch."""
        runs = [
            {'prettyref': 'main', 'workflow_id': 'ci.yml', 'status': 'success',
             'title': 'Test', 'id': 1},
            {'prettyref': 'main', 'workflow_id': 'lint.yml', 'status': 'success',
             'title': 'Test', 'id': 2},
            {'prettyref': 'feat', 'workflow_id': 'ci.yml', 'status': 'running',
             'title': 'Feature', 'id': 3},
        ]

        groups = hive_ci_popup._build_branch_groups(runs)

        assert len(groups) == 2
        branches = {g['branch'] for g in groups}
        assert branches == {'main', 'feat'}

    def test_keeps_latest_per_workflow(self) -> None:
        """Keeps only the latest run per workflow per branch."""
        runs = [
            {'prettyref': 'main', 'workflow_id': 'ci.yml', 'status': 'success',
             'title': 'Latest', 'id': 2},
            {'prettyref': 'main', 'workflow_id': 'ci.yml', 'status': 'failure',
             'title': 'Old', 'id': 1},
        ]

        groups = hive_ci_popup._build_branch_groups(runs)

        assert len(groups) == 1
        assert groups[0]['workflows']['ci']['status'] == 'success'


class TestCollectPrNumbers:
    """Tests for _collect_pr_numbers()."""

    def test_extracts_pr_numbers_from_runs(self) -> None:
        """Extracts PR numbers from run refs."""
        runs = [
            {'prettyref': '#57', 'workflow_id': 'ci.yml'},
            {'prettyref': '#58', 'workflow_id': 'ci.yml'},
            {'prettyref': 'main', 'workflow_id': 'ci.yml'},
        ]

        result = hive_ci_popup._collect_pr_numbers(runs)

        assert result == {57, 58}


class TestGhRunMapping:
    """Tests for gh-dialect CI run status & record normalization."""

    @pytest.mark.parametrize(('status', 'conclusion', 'expected'), [
        ('in_progress', None, 'running'),
        ('queued', None, 'waiting'),
        ('waiting', None, 'waiting'),
        ('pending', None, 'waiting'),
        ('requested', None, 'waiting'),
        ('completed', 'success', 'success'),
        ('completed', 'failure', 'failure'),
        ('completed', 'timed_out', 'failure'),
        ('completed', 'startup_failure', 'failure'),
        ('completed', 'action_required', 'failure'),
        ('completed', 'error', 'failure'),
        ('completed', 'cancelled', 'cancelled'),
        ('completed', 'skipped', 'skipped'),
        ('completed', 'neutral', 'skipped'),
        ('completed', 'weird', 'unknown'),
        ('success', None, 'success'),
        ('bogus', None, 'unknown'),
    ])
    def test_map_gh_run_status(self, status, conclusion, expected) -> None:
        assert hive_ci_popup._map_gh_run_status(status, conclusion) == expected

    def test_normalize_gh_run(self) -> None:
        raw = {
            'databaseId': 42,
            'workflowName': 'ci.yml',
            'displayTitle': 'Add widget',
            'headBranch': '#19',
            'status': 'completed',
            'conclusion': 'success',
            'createdAt': '2026-07-01T12:00:00Z',
            'startedAt': '2026-07-01T12:01:00Z',
        }
        assert hive_ci_popup._normalize_gh_run(raw) == {
            'id': 42,
            'prettyref': '#19',
            'workflow_id': 'ci.yml',
            'title': 'Add widget',
            'status': 'success',
            'started': '2026-07-01T12:01:00Z',
        }

    @pytest.mark.parametrize(('raw', 'expected_id'), [
        ({'databaseId': None, 'id': 42}, 42),
        ({'databaseId': '100'}, 100),
        ({'databaseId': 'run-abc'}, 0),
        ({'databaseId': None, 'id': None}, 0),
    ])
    def test_normalize_gh_run_id_coercion_and_fallback(
            self, raw, expected_id) -> None:
        normalized = hive_ci_popup._normalize_gh_run(raw)
        assert normalized['id'] == expected_id
        assert isinstance(normalized['id'], int)

    def test_parse_forgejo_remote_handles_malformed_url_and_git_ssh(self) -> None:
        assert hive_ci_popup._parse_forgejo_remote(
            'ssh://git@[broken/acme/widget') is None
        assert hive_ci_popup._parse_forgejo_remote(
            'https://host:badport/acme/widget') is None
        assert hive_ci_popup._parse_forgejo_remote(
            'git+ssh://git@git.example.com/acme/widget.git') == (
                'git+ssh://git.example.com', 'acme', 'widget')


class TestForgeCliPopup:
    """Tests for forge-host / GitHub CLI dispatch in hive-ci-popup."""

    @pytest.fixture
    def cli_env(self, tmp_path: Path, monkeypatch):
        import os
        bin_dir = tmp_path / 'bin'
        bin_dir.mkdir()
        log = tmp_path / 'calls.jsonl'
        script = f'''#!{sys.executable}
import json, os, sys
name = os.path.basename(sys.argv[0])
with open({str(log)!r}, 'a') as f:
    f.write(json.dumps([name] + sys.argv[1:]) + '\\n')
if name == 'ssh':
    aliases = {{'forge-alias': 'forge.example.com', 'github-acme': 'github.com'}}
    print('hostname ' + aliases.get(sys.argv[-1], sys.argv[-1]))
    sys.exit(0)
if sys.argv[1:3] == ['run', 'list']:
    sys.stdout.write(os.environ.get('FAKE_RUNS_' + name.upper(), '[]'))
    sys.exit(int(os.environ.get('FAKE_RC_' + name.upper(), '0')))
if sys.argv[1:3] == ['pr', 'view']:
    sys.stdout.write(os.environ.get('FAKE_PR_' + name.upper(), '{{"state":"MERGED"}}'))
    sys.exit(0)
sys.exit(1)
'''
        for name in ('ssh', 'gh', 'ghacme', 'myforge'):
            prog = bin_dir / name
            prog.write_text(script)
            prog.chmod(0o755)
        cfg = tmp_path / 'gitconfig'
        monkeypatch.setenv('GIT_CONFIG_GLOBAL', str(cfg))
        monkeypatch.setenv('GIT_CONFIG_NOSYSTEM', '1')
        monkeypatch.setenv('PATH', f'{bin_dir}{os.pathsep}{os.environ["PATH"]}')
        monkeypatch.setattr(hive_ci_popup, '_gh_org_config', None)
        monkeypatch.setattr(hive_ci_popup, '_forge_host_config', None)
        monkeypatch.setattr(hive_ci_popup, '_ssh_hostnames', {})
        monkeypatch.setattr(hive_ci_popup, '_ssh_host_locks', {})
        return tmp_path, cfg, log

    def test_forge_cli_selection_for_github_custom_and_forgejo(self, cli_env):
        _tmp, cfg, _log = cli_env
        cfg.write_text(
            '[gh-org "acme"]\n\tcommand = ghacme\n'
            '[forge-host "forge.example.com"]\n\tcommand = myforge\n')
        assert hive_ci_popup._forge_cli_for_remote(
            'git@github-acme:acme/widget.git') == ('gh', 'ghacme')
        assert hive_ci_popup._forge_cli_for_remote(
            'ssh://git@forge-alias/acme/widget.git') == ('gh', 'myforge')
        assert hive_ci_popup._forge_cli_for_remote(
            'https://git.example.com/acme/widget.git') == ('fj', 'fj')

    def test_main_renders_runs_and_pr_state_from_forge_host_cli(
            self, cli_env, monkeypatch, capsys):
        tmp, cfg, log = cli_env
        cfg.write_text('[forge-host "forge.example.com"]\n\tcommand = myforge\n')
        hive_root = tmp / 'hive'
        ws = hive_root / 'repo-1'
        ws.mkdir(parents=True)
        (ws / '.git').mkdir()
        monkeypatch.setattr(
            hive_ci_popup, '_git',
            lambda *args, cwd=None: 'ssh://git@forge-alias/acme/widget.git'
            if args == ('remote', 'get-url', 'origin') else None)
        monkeypatch.setenv('FAKE_RUNS_MYFORGE', json.dumps([
            {
                'databaseId': 10,
                'workflowName': 'ci.yml',
                'displayTitle': 'Merge feature',
                'headBranch': '#7',
                'status': 'completed',
                'conclusion': 'success',
                'startedAt': '2026-07-01T12:00:00Z',
            },
        ]))
        monkeypatch.setenv('FAKE_PR_MYFORGE', json.dumps({'state': 'MERGED'}))
        monkeypatch.setattr(sys, 'argv', [
            'hive-ci-popup', '--hive-root', str(hive_root), '--width', '80'])
        hive_ci_popup.main()
        out = capsys.readouterr().out
        assert 'acme/widget' in out
        assert 'PR #7' in out
        assert '\033[2;9m' in out  # strikethrough for merged PR
        assert '1 repo(s), 1 runs' in out
        calls = [json.loads(line) for line in log.read_text().splitlines()]
        assert calls[0] == ['ssh', '-G', '--', 'forge-alias']
        assert calls[1][:4] == ['myforge', 'run', 'list', '--limit']
        assert calls[2] == ['myforge', 'pr', 'view', '7', '--json', 'state']

    def test_get_cli_runs_surfaces_error(self, cli_env, monkeypatch, capsys):
        tmp, _cfg, _log = cli_env
        monkeypatch.setenv('FAKE_RC_MYFORGE', '1')
        assert hive_ci_popup._get_cli_runs('myforge', tmp) == []
        assert 'CLI error (myforge)' in capsys.readouterr().out

    def test_get_cli_runs_handles_null_bad_json_and_timeout(
            self, cli_env, monkeypatch, capsys):
        import subprocess
        tmp, _cfg, _log = cli_env
        monkeypatch.setenv('FAKE_RUNS_MYFORGE', 'null')
        assert hive_ci_popup._get_cli_runs('myforge', tmp) == []
        assert capsys.readouterr().out == ''

        monkeypatch.setenv('FAKE_RUNS_MYFORGE', 'not-json')
        assert hive_ci_popup._get_cli_runs('myforge', tmp) == []
        assert 'unreadable output' in capsys.readouterr().out

        with mock.patch.object(
                hive_ci_popup.subprocess, 'run',
                side_effect=subprocess.TimeoutExpired(['myforge'], 15)):
            assert hive_ci_popup._get_cli_runs('myforge', tmp) == []
        assert 'timed out' in capsys.readouterr().out

    @pytest.mark.parametrize(('payload', 'expected'), [
        ({'state': 'OPEN', 'merged': False,
          'mergedAt': '0001-01-01T00:00:00Z'}, 'open'),
        ({'state': 'OPEN', 'mergedAt': '0001-01-01T00:00:00Z'}, 'open'),
        ({'state': 'OPEN', 'merged': 'false'}, 'open'),
        ({'state': 'CLOSED', 'merged': False,
          'mergedAt': '2026-09-01T00:00:00Z'}, 'closed'),
        ({'state': 'CLOSED', 'mergedAt': '2026-09-01T00:00:00Z'}, 'merged'),
        ({'state': 'MERGED'}, 'merged'),
        ({'state': 'CLOSED', 'merged': True}, 'merged'),
    ])
    def test_get_cli_pr_state_guards_zero_timestamps(
            self, cli_env, monkeypatch, payload, expected):
        tmp, _cfg, _log = cli_env
        monkeypatch.setenv('FAKE_PR_MYFORGE', json.dumps(payload))
        assert hive_ci_popup._get_cli_pr_state('myforge', tmp, 7) == expected

    def test_main_dedupes_config_errors_and_counts_in_height_file(
            self, cli_env, monkeypatch, capsys):
        tmp, cfg, _log = cli_env
        cfg.write_text('[forge-host "broken"\n')
        hive_root = tmp / 'hive'
        for name in ('repo-a', 'repo-b'):
            ws = hive_root / name
            ws.mkdir(parents=True)
            (ws / '.git').mkdir()
        remotes = {
            str(hive_root / 'repo-a'): 'https://forge.example.com/acme/a.git',
            str(hive_root / 'repo-b'): 'https://forge.example.com/acme/b.git',
        }
        monkeypatch.setattr(
            hive_ci_popup, '_git',
            lambda *args, cwd=None: remotes.get(str(cwd))
            if args == ('remote', 'get-url', 'origin') else None)
        height_file = tmp / 'height'
        monkeypatch.setattr(sys, 'argv', [
            'hive-ci-popup', '--hive-root', str(hive_root),
            '--height-file', str(height_file)])
        hive_ci_popup.main()
        out = capsys.readouterr().out
        assert out.count('Forge config error:') == 1
        assert int(height_file.read_text()) == len(out.splitlines())

    def test_main_disambiguates_same_owner_repo_across_forges(
            self, cli_env, monkeypatch, capsys):
        tmp, cfg, _log = cli_env
        cfg.write_text(
            '[gh-org "acme"]\n\tcommand = ghacme\n'
            '[forge-host "forge.example.com"]\n\tcommand = myforge\n')
        hive_root = tmp / 'hive'
        for name in ('ws-1', 'ws-2'):
            ws = hive_root / name
            ws.mkdir(parents=True)
            (ws / '.git').mkdir()
        remotes = {
            str(hive_root / 'ws-1'): 'git@github-acme:acme/widget.git',
            str(hive_root / 'ws-2'): 'ssh://git@forge-alias/acme/widget.git',
        }
        monkeypatch.setattr(
            hive_ci_popup, '_git',
            lambda *args, cwd=None: remotes.get(str(cwd))
            if args == ('remote', 'get-url', 'origin') else None)
        run = lambda rid, title: json.dumps([{
            'databaseId': rid, 'workflowName': 'ci.yml',
            'displayTitle': title, 'headBranch': 'main',
            'status': 'completed', 'conclusion': 'success',
            'startedAt': '2026-07-01T12:00:00Z',
        }])
        monkeypatch.setenv('FAKE_RUNS_GHACME', run(1, 'GitHub run'))
        monkeypatch.setenv('FAKE_RUNS_MYFORGE', run(2, 'Forge run'))
        monkeypatch.setattr(sys, 'argv', [
            'hive-ci-popup', '--hive-root', str(hive_root), '--width', '90'])
        hive_ci_popup.main()
        out = capsys.readouterr().out
        assert 'github.com/acme/widget' in out
        assert 'forge.example.com/acme/widget' in out
        assert 'GitHub run' in out
        assert 'Forge run' in out

    def test_main_forgejo_http_api_regression(
            self, cli_env, monkeypatch, capsys):
        tmp, _cfg, _log = cli_env
        hive_root = tmp / 'hive'
        ws = hive_root / 'repo-1'
        ws.mkdir(parents=True)
        (ws / '.git').mkdir()
        monkeypatch.setattr(
            hive_ci_popup, '_git',
            lambda *args, cwd=None: 'https://git.example.com/acme/widget.git'
            if args == ('remote', 'get-url', 'origin') else None)
        monkeypatch.setattr(
            hive_ci_popup, '_get_token_from_credentials', lambda base: 'tok')
        monkeypatch.setattr(
            hive_ci_popup, '_get_runs',
            lambda base, owner, repo, tok, limit=12: [{
                'id': 5, 'prettyref': 'main', 'workflow_id': 'ci.yml',
                'title': 'Forgejo run', 'status': 'success',
                'started': '2026-07-01T12:00:00Z',
            }])
        monkeypatch.setattr(sys, 'argv', [
            'hive-ci-popup', '--hive-root', str(hive_root), '--width', '90'])
        hive_ci_popup.main()
        out = capsys.readouterr().out
        assert 'acme/widget' in out
        assert 'Forgejo run' in out
