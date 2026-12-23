#!/usr/bin/env python3
"""Tests for hive.py tmux dev-session support (ADR-0063)."""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, call, patch

import pytest

# Import the module under test.
_SCRIPTS_DIR = Path(__file__).resolve().parents[1] / 'scripts'
sys.path.insert(0, str(_SCRIPTS_DIR))
import hive


# --- Fixtures ----------------------------------------------------------------


@pytest.fixture
def fake_hive(tmp_path):
    """A hive root with three numbered workspaces plus a non-repo directory."""
    hive_root = tmp_path / 'infra'
    hive_root.mkdir()
    for name in ['widget-1', 'widget-2', 'widget-3']:
        ws = hive_root / name
        ws.mkdir()
        (ws / '.git').mkdir()
    (hive_root / 'notes').mkdir()  # must be ignored — no .git
    return hive_root


# --- Palette -----------------------------------------------------------------


class TestPalette:
    def test_palette_has_eight_entries(self):
        assert len(hive._SHELL_PALETTE) == 8

    def test_every_entry_has_all_fields(self):
        required = {'name', 'rgb', 'c256',
                    'primary', 'background', 'foreground', 'inactive_bg'}
        for color in hive._SHELL_PALETTE:
            assert required <= set(color), f'missing fields in {color}'

    def test_hex_fields_are_hex(self):
        for color in hive._SHELL_PALETTE:
            for key in ('primary', 'background', 'foreground', 'inactive_bg'):
                val = color[key]
                assert val.startswith('#') and len(val) == 7

    def test_names_unique(self):
        names = [c['name'] for c in hive._SHELL_PALETTE]
        assert len(names) == len(set(names))


class TestHiveColor:
    def test_positional_assignment(self, tmp_path):
        a = tmp_path / 'a'
        a.mkdir()
        b = tmp_path / 'b'
        b.mkdir()
        with patch.object(hive, '_load_apiary', return_value=[a, b]):
            assert hive._hive_color(a) == hive._SHELL_PALETTE[0]
            assert hive._hive_color(b) == hive._SHELL_PALETTE[1]

    def test_wraps_past_palette_size(self, tmp_path):
        hives = []
        for i in range(len(hive._SHELL_PALETTE) + 1):
            d = tmp_path / f'h{i}'
            d.mkdir()
            hives.append(d)
        with patch.object(hive, '_load_apiary', return_value=hives):
            # The 9th hive wraps back to palette[0].
            assert hive._hive_color(hives[-1]) == hive._SHELL_PALETTE[0]

    def test_unknown_hive_falls_back_to_first(self, tmp_path):
        known = tmp_path / 'known'
        known.mkdir()
        other = tmp_path / 'other'
        other.mkdir()
        with patch.object(hive, '_load_apiary', return_value=[known]):
            assert hive._hive_color(other) == hive._SHELL_PALETTE[0]


# --- Config generation -------------------------------------------------------


class TestGenerateTmuxConfig:
    def test_sources_base_config(self, fake_hive):
        conf = hive._generate_tmux_config(fake_hive, hive._SHELL_PALETTE[0])
        assert 'source-file ~/.tmux/tmux.conf' in conf

    def test_exports_hive_env(self, fake_hive):
        color = hive._SHELL_PALETTE[2]
        conf = hive._generate_tmux_config(fake_hive, color)
        assert f'set-environment HIVE_NAME "{fake_hive.name}"' in conf
        assert f'set-environment HIVE_ROOT "{fake_hive.resolve()}"' in conf
        assert f'set-environment HIVE_COLOR "{color["name"]}"' in conf
        assert f'set-environment HIVE_COLOR_RGB "{color["rgb"]}"' in conf
        assert f'set-environment HIVE_COLOR_256 "{color["c256"]}"' in conf

    def test_status_bar_uses_palette_hex(self, fake_hive):
        color = hive._SHELL_PALETTE[3]
        conf = hive._generate_tmux_config(fake_hive, color)
        assert color['background'] in conf
        assert color['primary'] in conf
        assert color['inactive_bg'] in conf

    def test_session_scoped_no_global_flag(self, fake_hive):
        conf = hive._generate_tmux_config(fake_hive, hive._SHELL_PALETTE[0])
        # Hive-specific settings must be session-scoped (never `set -g`).
        assert 'set -g ' not in conf
        assert 'set status-style' in conf

    def test_keybindings_guard_on_hive_root(self, fake_hive):
        conf = hive._generate_tmux_config(fake_hive, hive._SHELL_PALETTE[0])
        for key in ('bind 0', 'bind c', 'bind b', 'bind p', 'bind g', 'bind G',
                    'bind C-g', 'bind R', 'bind r'):
            assert key in conf
        assert '$HIVE_ROOT' in conf

    def test_zero_selects_window_ten_only_in_hive_sessions(self, fake_hive):
        conf = hive._generate_tmux_config(fake_hive, hive._SHELL_PALETTE[0])
        bindings = [line for line in conf.splitlines()
                    if line.startswith('bind 0 ')]
        assert len(bindings) == 1
        binding = bindings[0]
        assert "'[ -n \"$HIVE_ROOT\" ]'" in binding
        assert "'select-window -t :=10'" in binding
        assert "'select-window -t :=0'" in binding

    def test_invokes_hive_tmux_subcommands(self, fake_hive):
        conf = hive._generate_tmux_config(fake_hive, hive._SHELL_PALETTE[0])
        assert 'hive tmux label-window' in conf
        assert 'hive tmux refresh-labels' in conf
        assert 'hive tmux status-context' in conf
        assert 'hive tmux turn-refresh' in conf
        assert 'hive tmux pairs' in conf
        assert 'set-hook after-new-window' in conf
        assert 'hive tmux popup' in conf
        assert 'hive tmux runs' in conf
        assert 'hive tmux --hive' in conf
        assert 'hive-ci-popup' in conf

    def test_popup_bindings_target_originating_client(self, fake_hive):
        conf = hive._generate_tmux_config(fake_hive, hive._SHELL_PALETTE[0])
        popup_lines = [line for line in conf.splitlines()
                       if 'hive tmux popup' in line]
        assert len(popup_lines) == 5
        # hive reads the pane's directory itself (_tmux_popup): no --cwd.
        assert all('hive tmux popup --client=#{client_name} '
                   '--pane=#{pane_id} hive ' in line for line in popup_lines)

    def test_status_right_is_bounded(self, fake_hive):
        conf = hive._generate_tmux_config(fake_hive, hive._SHELL_PALETTE[0])
        assert 'set status-right-length 60' in conf
        assert '@hive_turn_pair_line' in conf
        assert '#(hive tmux turn-refresh' not in conf
        assert 'rev-parse --abbrev-ref HEAD' not in conf

    def test_hooks_and_bindings_pass_the_session_id(self, fake_hive):
        # hive targets a session by its id (#73). An id is `$` and digits,
        # so `q:` escapes it fully on every tmux that has `q:`.
        conf = hive._generate_tmux_config(fake_hive, hive._SHELL_PALETTE[0])
        session = hive._TMUX_SESSION_ARG
        assert session == '#{q:session_id}'
        assert conf.count(f'refresh-labels {session} &&') == 2
        assert 'bind r run-shell -b' in conf
        assert f'turn-refresh {session} >/dev/null' in conf
        assert f'turn-refresh {session} --bust-cache' in conf
        assert f'hive tmux pairs {session};' in conf
        # The pane's id changes the `#()` text with the window, so tmux
        # reruns it at once on a switch; the width can be empty, so it goes
        # last.
        assert (f'#(hive tmux status-context {session} #{{pane_id}}'
                ' #{client_width})' in conf)

    def test_shell_command_lines_carry_only_ids_and_numbers(self, fake_hive):
        # The hooks, the bindings and status-right's `#()` run their command
        # lines through the shell once tmux expands them. A path, a name or
        # a title there could run commands: before tmux 3.8, `q:` leaves a
        # newline, tab, `{` and `}` unescaped (#73). So these lines carry
        # only ids tmux makes and numbers, and no escaping depends on the
        # tmux version: an id is `$`, `@` or `%` and digits; a client name
        # is the client's tty path or `client-<pid>`.
        conf = hive._generate_tmux_config(fake_hive, hive._SHELL_PALETTE[0])
        commands = []
        for line in conf.splitlines():
            if line.startswith(('set-hook ', 'bind ')):
                commands.append(line)
            elif line.startswith('set status-right '):
                commands.append(line[line.index('#('):])
        assert len(commands) == 14  # 3 hooks, 10 bindings, status-context
        formats = {f for command in commands
                   for f in re.findall(r'#\{[^}]*\}', command)}
        assert formats == {'#{q:session_id}', '#{window_id}', '#{pane_id}',
                           '#{client_name}', '#{client_width}'}
        assert conf.count('#(') == 1  # status-context's, the only job

    def test_window_selection_refreshes_turn_state_without_pane_polling(
            self, fake_hive):
        conf = hive._generate_tmux_config(fake_hive, hive._SHELL_PALETTE[0])
        hooks = {line.split(' ', 2)[1]: line for line in conf.splitlines()
                 if line.startswith('set-hook after-')}
        assert ("'hive tmux label-window #{window_id}; hive tmux turn-refresh"
                " #{q:session_id} --if-idle >/dev/null'"
                in hooks['after-select-window'])
        assert 'turn-refresh' not in hooks['after-select-pane']
        assert 'turn-refresh' not in hooks['after-new-window']

    def test_new_window_is_labeled_from_where_it_was_opened(self, fake_hive):
        # The hook runs as the new pane's process starts, before tmux 3.7
        # may see it in its directory (TestPanePathTmuxProbe). `--new` has
        # hive read the directory it was opened in.
        conf = hive._generate_tmux_config(fake_hive, hive._SHELL_PALETTE[0])
        hooks = {line.split(' ', 2)[1]: line for line in conf.splitlines()
                 if line.startswith('set-hook after-')}
        assert hooks['after-new-window'].endswith(
            "'hive tmux label-window --new #{window_id}'\"")

    def test_window_formats_compose_run_and_turn_suffixes(self):
        assert '@hive_run_suffix' in hive._WINDOW_STATUS_FORMAT
        assert '@hive_turn_suffix' in hive._WINDOW_STATUS_FORMAT
        assert '@hive_run_suffix' in hive._WINDOW_STATUS_CURRENT_FORMAT
        assert '@hive_turn_suffix' in hive._WINDOW_STATUS_CURRENT_FORMAT


class TestWriteTmuxConfig:
    def test_writes_to_tmux_dir(self, fake_hive, tmp_path):
        with patch.object(hive, '_TMUX_DIR', tmp_path / 'hive-tmux'):
            path = hive._write_tmux_config(fake_hive, hive._SHELL_PALETTE[0])
        assert path.name == f'{fake_hive.name}.conf'
        assert path.is_file()
        assert 'source-file' in path.read_text()


# --- Session helpers ---------------------------------------------------------


class TestSessionHelpers:
    def test_tmux_value_keeps_the_value_as_tmux_has_it(self):
        # `-u`: for a client it takes for non-UTF-8, tmux turns a newline or
        # tab into `_`. Only the newline tmux ends its output with goes.
        shown = subprocess.CompletedProcess(
            [], 0, stdout=b'/x\ny\tz\n\n', stderr=b'')
        with patch.object(hive.subprocess, 'run', return_value=shown) as run:
            assert hive._tmux_value('@1', '#{pane_current_path}') == (
                '/x\ny\tz\n')
        run.assert_called_once_with(
            ['tmux', '-u', 'display-message', '-p', '-t', '@1',
             '#{pane_current_path}'], capture_output=True)

    def test_tmux_value_is_none_when_tmux_fails(self):
        failed = subprocess.CompletedProcess(
            [], 1, stdout=b'', stderr=b"can't find window: @9")
        with patch.object(hive.subprocess, 'run', return_value=failed):
            assert hive._tmux_value('@9', '#{pane_current_path}') is None

    def test_next_session_num_empty(self):
        assert hive._next_session_num('infra', []) == 0

    def test_next_session_num_skips_used(self):
        sessions = ['infra-0', 'infra-2', 'flow-app-1']
        assert hive._next_session_num('infra', sessions) == 3

    def test_next_session_num_ignores_non_numeric(self):
        assert hive._next_session_num('infra', ['infra-foo']) == 0

    def test_is_hive_session_needs_exactly_name_dash_number(self):
        assert hive._is_hive_session('home', 'home-0')
        assert hive._is_hive_session('home', 'home-10')
        assert hive._is_hive_session('home', 'home-12')
        # hive numbers from 0 without leading zeros, in ASCII digits only.
        for other in ('home-dc-0', 'home-', 'home-x', 'home0', 'xhome-0',
                      'home-0-1', 'home-²', 'home-01', 'home-00',
                      'home-٣', 'home-1٣'):
            assert not hive._is_hive_session('home', other), other

    def test_is_hive_session_treats_name_literally(self):
        # A regex metacharacter in a hive name must not widen the match.
        assert not hive._is_hive_session('a.b', 'axb-0')
        assert hive._is_hive_session('a.b', 'a.b-0')

    def test_next_session_num_ignores_extending_hive(self):
        assert hive._next_session_num('home', ['home-dc-5', 'home-1']) == 2

    def test_workspace_number(self):
        assert hive._workspace_number('widget-3') == '3'
        assert hive._workspace_number('flow-app-12') == '12'
        assert hive._workspace_number('noname') is None

    def test_discover_workspaces(self, fake_hive):
        names = [w.name for w in hive._discover_workspaces(fake_hive)]
        assert names == ['widget-1', 'widget-2', 'widget-3']

    def test_discover_workspaces_sorts_numeric_suffixes_naturally(self, fake_hive):
        for name in ('widget-9', 'widget-10', 'docs', 'alpha-2'):
            workspace = fake_hive / name
            workspace.mkdir()
            (workspace / '.git').mkdir()
        names = [w.name for w in hive._discover_workspaces(fake_hive)]
        assert names == [
            'alpha-2', 'docs', 'widget-1', 'widget-2', 'widget-3',
            'widget-9', 'widget-10',
        ]


class TestResolveTmuxHive:
    def test_resolves_by_short_name(self, fake_hive):
        with patch.object(hive, '_load_apiary', return_value=[fake_hive]):
            assert hive._resolve_tmux_hive(fake_hive.name) == fake_hive

    def test_resolves_by_path(self, fake_hive):
        with patch.object(hive, '_load_apiary', return_value=[fake_hive]):
            assert hive._resolve_tmux_hive(str(fake_hive)) == fake_hive

    def test_path_outside_apiary_allowed(self, fake_hive):
        with patch.object(hive, '_load_apiary', return_value=[]):
            assert hive._resolve_tmux_hive(str(fake_hive)) == fake_hive

    def test_unknown_name_returns_none(self):
        with patch.object(hive, '_load_apiary', return_value=[]):
            assert hive._resolve_tmux_hive('nonesuch') is None

    def test_no_arg_detects_from_cwd(self, fake_hive):
        with patch.object(hive, '_find_hive_root', return_value=fake_hive):
            assert hive._resolve_tmux_hive(None) == fake_hive


# --- Window labeling ---------------------------------------------------------


class TestShortenBranch:
    def test_strips_prefix(self):
        assert hive._shorten_branch('feat/audio-manager') == 'audio-manager'

    def test_truncates_long(self):
        assert hive._shorten_branch('feat/' + 'x' * 40) == 'x' * 14 + '..'

    def test_plain_branch_unchanged(self):
        assert hive._shorten_branch('hotfix') == 'hotfix'


class TestCompactBranch:
    branch = 'fix/automatic-publication-receipt-ledger'

    def test_preserves_kind_with_task_initials(self):
        assert hive._compact_branch(self.branch, 10) == 'fix/aprl'

    def test_initializes_kind_at_six_columns(self):
        assert hive._compact_branch(self.branch, 6) == 'f/aprl'

    def test_drops_kind_at_four_columns(self):
        assert hive._compact_branch(self.branch, 4) == 'aprl'

    def test_short_branch_passes_through(self):
        assert hive._compact_branch('main', 10) == 'main'

    def test_single_word_branch_is_bounded(self):
        assert hive._compact_branch('authorization', 4) == 'auth'


class TestBranchFieldWidth:
    def test_wide_client_uses_ten_columns(self):
        assert hive._branch_field_width('120', 'workingal-1', '9') == 10

    def test_narrow_client_steps_down(self):
        assert hive._branch_field_width('116', 'workingal-1', '9') == 6
        assert hive._branch_field_width('114', 'workingal-1', '9') == 4
        assert hive._branch_field_width('113', 'workingal-1', '9') == 0

    def test_reserves_turn_pair_run_glyphs_two_digit_tabs_and_sync(self):
        assert hive._branch_field_width('121', 'workingal-1', '10') == 4
        assert hive._branch_field_width('120', 'workingal-1', '10') == 0

    def test_invalid_dimensions_fail_to_small_field(self):
        assert hive._branch_field_width('unknown', 'workingal-1', '9') == 4


class TestTmuxStatusContext:
    def test_prints_fixed_width_compact_branch(self, capsys):
        def fake_git_out(args, cwd=None):
            if args[:2] == ['rev-parse', '--show-toplevel']:
                return '/repo'
            if args[:2] == ['rev-parse', '--abbrev-ref']:
                return 'fix/automatic-publication-receipt-ledger'
            return None

        with patch.object(hive, '_git_out', side_effect=fake_git_out), \
             patch.object(hive, '_tmux_git_sync') as git_sync:
            hive._tmux_status_context('/repo', '120', 'workingal-1', '9',
                                      client_activity=1700000000.0)
        assert capsys.readouterr().out == 'fix/aprl   | '
        git_sync.assert_called_once_with(
            '/repo', client_activity=1700000000.0)

    def test_prints_nothing_when_tabs_consume_width(self, capsys):
        with patch.object(hive, '_git_out') as git_out:
            hive._tmux_status_context('/repo', '77', 'workingal-1', '9')
        assert capsys.readouterr().out == ''
        git_out.assert_not_called()


def _tmux_listing(cmd, rows):
    """What tmux prints for `rows` under the `-F` format in `cmd`."""
    fmt = cmd[cmd.index('-F') + 1]
    mark = fmt[fmt.rindex('<hive-'):]
    return ''.join(mark.join(row) + mark + '\n' for row in rows)


def _git_out_for_branch(branch):
    """Build a fake _git_out that reports a given current branch."""
    def fake(args, cwd=None):
        if args[:2] == ['rev-parse', '--abbrev-ref']:
            return branch
        return None
    return fake


class TestComputeWindowLabel:
    def test_default_branch_is_bare_name(self, tmp_path):
        ws = tmp_path / 'widget-1'
        ws.mkdir()
        with patch.object(hive, '_git_out', _git_out_for_branch('main')), \
             patch.object(hive, '_default_branch', return_value='main'):
            data = hive._compute_window_label(ws)
        assert data['label'] == 'widget-1'
        assert data['pr'] is None

    def test_feature_branch_without_pr(self, tmp_path):
        ws = tmp_path / 'widget-1'
        ws.mkdir()
        with patch.object(hive, '_git_out', _git_out_for_branch('feat/thing')), \
             patch.object(hive, '_default_branch', return_value='main'), \
             patch.object(hive, '_get_pr_info', return_value=None):
            data = hive._compute_window_label(ws)
        assert data['label'] == 'widget-1/thing'

    def test_feature_branch_with_open_pr(self, tmp_path):
        ws = tmp_path / 'widget-1'
        ws.mkdir()
        with patch.object(hive, '_git_out', _git_out_for_branch('feat/thing')), \
             patch.object(hive, '_default_branch', return_value='main'), \
             patch.object(hive, '_get_pr_info',
                          return_value={'number': 42, 'state': 'open'}):
            data = hive._compute_window_label(ws)
        assert data['label'] == 'widget-1#42'
        assert data['pr'] == 42

    def test_closed_pr_not_used(self, tmp_path):
        ws = tmp_path / 'widget-1'
        ws.mkdir()
        with patch.object(hive, '_git_out', _git_out_for_branch('feat/thing')), \
             patch.object(hive, '_default_branch', return_value='main'), \
             patch.object(hive, '_get_pr_info',
                          return_value={'number': 7, 'state': 'merged'}):
            data = hive._compute_window_label(ws)
        assert data['label'] == 'widget-1/thing'
        assert data['pr'] is None


class TestLabelCacheKey:
    def test_includes_leaf_name(self, tmp_path):
        ws = tmp_path / 'widget-1'
        ws.mkdir()
        key = hive._label_cache_key(ws)
        assert key.startswith('label-widget-1-')

    def test_distinct_for_same_leaf_different_path(self, tmp_path):
        a = tmp_path / 'hive-a' / 'widget-1'
        b = tmp_path / 'hive-b' / 'widget-1'
        a.mkdir(parents=True)
        b.mkdir(parents=True)
        assert hive._label_cache_key(a) != hive._label_cache_key(b)


class TestLabelWindow:
    def test_non_git_dir_uses_basename(self, tmp_path):
        pane = tmp_path / 'somedir'
        pane.mkdir()
        calls = []

        def fake_run(cmd, **kw):
            calls.append(cmd)
            return MagicMock(returncode=0, stdout='')

        with patch.object(hive, '_git_out', return_value=None), \
             patch.object(hive.subprocess, 'run', side_effect=fake_run):
            hive._tmux_label_window(str(pane), '@1')
        assert ['tmux', 'rename-window', '-t', '@1', 'somedir'] in calls
        assert ['tmux', 'set-window-option', '-t', '@1',
                'window-status-format', hive._WINDOW_STATUS_FORMAT] in calls
        assert ['tmux', 'set-window-option', '-t', '@1',
                'window-status-current-format',
                hive._WINDOW_STATUS_CURRENT_FORMAT] in calls

    def test_missing_pane_path_is_noop(self):
        with patch.object(hive.subprocess, 'run') as run:
            hive._tmux_label_window('', '@1')
            hive._tmux_label_window('/does/not/exist/xyz', '@1')
        run.assert_not_called()

    def test_fresh_cache_skips_recompute(self, tmp_path):
        ws = tmp_path / 'widget-1'
        (ws / '.git').mkdir(parents=True)
        tmux_dir = tmp_path / 'hive-tmux'

        def fake_git_out(args, cwd=None):
            if args[:2] == ['rev-parse', '--show-toplevel']:
                return str(ws)
            if args[:2] == ['rev-parse', '--abbrev-ref']:
                return 'feat/thing'
            return None

        compute = MagicMock(return_value={
            'branch': 'feat/thing', 'default': 'main',
            'pr': 5, 'label': 'widget-1#5',
        })
        with patch.object(hive, '_TMUX_DIR', tmux_dir), \
             patch.object(hive, '_git_out', side_effect=fake_git_out), \
             patch.object(hive, '_compute_window_label', compute), \
             patch.object(hive.subprocess, 'run',
                          return_value=MagicMock(returncode=0)):
            hive._tmux_label_window(str(ws), '@1')
            hive._tmux_label_window(str(ws), '@1')
        # Second call must hit the cache — compute runs exactly once.
        assert compute.call_count == 1

    def test_branch_change_invalidates_cache(self, tmp_path):
        ws = tmp_path / 'widget-1'
        (ws / '.git').mkdir(parents=True)
        tmux_dir = tmp_path / 'hive-tmux'
        branch = {'name': 'feat/one'}

        def fake_git_out(args, cwd=None):
            if args[:2] == ['rev-parse', '--show-toplevel']:
                return str(ws)
            if args[:2] == ['rev-parse', '--abbrev-ref']:
                return branch['name']
            return None

        compute = MagicMock(side_effect=lambda w: {
            'branch': branch['name'], 'default': 'main',
            'pr': None, 'label': f'widget-1/{branch["name"]}',
        })
        with patch.object(hive, '_TMUX_DIR', tmux_dir), \
             patch.object(hive, '_git_out', side_effect=fake_git_out), \
             patch.object(hive, '_compute_window_label', compute), \
             patch.object(hive.subprocess, 'run',
                          return_value=MagicMock(returncode=0)):
            hive._tmux_label_window(str(ws), '@1')
            branch['name'] = 'feat/two'  # branch changed under the cache
            hive._tmux_label_window(str(ws), '@1')
        assert compute.call_count == 2

    def test_writes_pr_cache_for_numbered_workspace(self, tmp_path):
        ws = tmp_path / 'infra' / 'widget-3'
        (ws / '.git').mkdir(parents=True)
        tmux_dir = tmp_path / 'hive-tmux'

        def fake_git_out(args, cwd=None):
            if args[:2] == ['rev-parse', '--show-toplevel']:
                return str(ws)
            if args[:2] == ['rev-parse', '--abbrev-ref']:
                return 'feat/thing'
            return None

        compute = MagicMock(return_value={
            'branch': 'feat/thing', 'default': 'main',
            'pr': 99, 'label': 'widget-3#99',
        })
        with patch.object(hive, '_TMUX_DIR', tmux_dir), \
             patch.object(hive, '_git_out', side_effect=fake_git_out), \
             patch.object(hive, '_compute_window_label', compute), \
             patch.object(hive.subprocess, 'run',
                          return_value=MagicMock(returncode=0)):
            hive._tmux_label_window(str(ws), '@1')
        pr_cache = tmux_dir / 'infra-3.pr'
        assert pr_cache.is_file()
        assert pr_cache.read_text() == '99'


class TestRefreshLabels:
    def test_refreshes_every_window_whatever_its_path_holds(self):
        odd = '/tmp/hive with spaces/a\tb\nc/widget-2'

        def listed(cmd, **kw):
            assert cmd[:2] == ['tmux', '-u'], cmd
            return MagicMock(returncode=0, stdout=_tmux_listing(
                cmd, [['@1', '/tmp/hive/widget-1'], ['@2', odd]]))

        with patch.object(hive.subprocess, 'run', side_effect=listed), \
             patch.object(hive, '_tmux_label_window') as label:
            refreshed = hive._tmux_refresh_labels('$1')

        assert refreshed is True
        label.assert_has_calls([
            call('/tmp/hive/widget-1', '@1'),
            call(odd, '@2'),
        ])

    def test_failed_list_is_reported(self):
        listed = MagicMock(returncode=1, stdout='', stderr='no session')
        with patch.object(hive.subprocess, 'run', return_value=listed), \
             patch.object(hive, '_tmux_label_window') as label:
            refreshed = hive._tmux_refresh_labels('missing')
        assert refreshed is False
        label.assert_not_called()


# --- turn indicator (ADR-0003) ----------------------------------------------


class TestTurnCommentClassifier:
    @pytest.mark.parametrize(('line', 'expected'), [
        ('Review disposition: LGTM at exact head `86e43ea0` against base '
         '`d2f42c47`.', 'approve'),
        ('Approved / LGTM on exact rebased head `83ebe092`.', 'approve'),
        ('Approved at `ca464e32`.', 'approve'),
        ('## Re-review: `174c671` — approved', 'approve'),
        ('Independent full-PR review at `c265a4f8` — **approved**, '
         'confirming the standing approval at this head.', 'approve'),
        ('Reviewed locally. No blocking findings.', 'approve'),
        ('Reviewed the PR diff in `tmux/tmux.conf`. No blocking findings.',
         'approve'),
        ('No blocking issues.', 'approve'),
        ('## Review — approve, one non-blocking nit', 'approve'),
        ('Approved. One non-blocking nit below.', 'approve'),
        ('LGTM with one nit', 'approve'),
        ('Approved on exact head `abcdef1`, one non-blocking nit.', 'approve'),
        ('Changes still requested on exact head `abcdef1`',
         'changes requested'),
        ('## Re-review — no new delta', 'no new delta'),
        ('Both blockers addressed in `ca464e3`; CI in flight.', 'completion'),
        ('Addressed the review notes in `6bafaf6`.', 'completion'),
        ('Fixed in dbc4f93.', 'completion'),
        ('Implemented the convergence fix and pushed `31e8a2b`.',
         'completion'),
        ('Rebased onto current main; new head `83ebe09`, CI in flight.',
         'completion'),
        ('Addressed all notes in the latest push:', 'completion'),
    ])
    def test_recognized_corpus_forms(self, line, expected):
        assert hive._classify_turn_comment(line) == expected

    @pytest.mark.parametrize('line', [
        'Cannot approve this yet',
        'Approval withheld pending the failing test',
        'Not ready for approval',
        'Approved with changes requested on abcdef1',
        'Pushed back on abcdef1',
        'LGTM-adjacent but blocked',
        'Rebased; the new head abcdef1 is not ready',
        'No blocking findings? Several, actually.',
        'Approved if CI passes',
        'LGTM except for the failing migration',
        'Approve after addressing the blocker',
        'Review: approved once the required test lands',
        'Approved provided that the migration is fixed',
        'LGTM assuming CI turns green',
        'Reviewed conditionally; no blocking findings.',
        'Approved pending CI',
        'Review at abcdef1 — approved, but changes requested on docs',
        'Approved, but do not merge',
        'LGTM — hold the merge',
        'approved (sarcasm)',
        'Approved / LGTM on exact rebased head abcdef1, but see the nit below',
        'Approved, one blocking nit',
        'Approved, one nit but do not merge',
    ])
    def test_mutation_negatives_never_direct_a_turn(self, line):
        assert hive._classify_turn_comment(line) == 'unrecognized'

    def test_one_exact_marker_overrides_first_line(self):
        body = 'Changes requested on exact head abcdef1\n\nHandoff: approve\n'
        assert hive._classify_turn_comment(body) == 'approve'

    @pytest.mark.parametrize('body', [
        'Progress note\n\n> Handoff: approve',
        'Progress note\n\n- Handoff: approve',
        'Progress note\n```\nHandoff: approve\n```',
        'Progress note\nHandoff: approve\nHandoff: addressed',
    ])
    def test_quoted_fenced_or_conflicting_markers_do_not_override(self, body):
        assert hive._classify_turn_comment(body) == 'unrecognized'

    def test_remote_summary_text_cannot_emit_terminal_controls(self):
        assert hive._turn_bounded_text(
            'Title\x1b]52;c;payload\x07\nnext') == 'Title ]52;c;payload next'


class TestTurnProcessIdentity:
    def _record(self, pid, ppid, comm, args):
        return {'pid': pid, 'ppid': ppid, 'tty': 'ttys001',
                'comm': comm, 'args': args}

    def test_symlinked_codex_entry_resolves_to_package(self, tmp_path):
        package = tmp_path / 'lib/node_modules/@openai/codex/bin'
        package.mkdir(parents=True)
        entry = package / 'codex.js'
        entry.write_text('')
        bindir = tmp_path / 'bin'
        bindir.mkdir()
        link = bindir / 'codex'
        link.symlink_to(entry)
        records = {
            10: self._record(10, 1, 'bash', 'bash'),
            11: self._record(11, 10, 'node', f'node {link}'),
        }
        assert hive._turn_process_agent(10, records) == 'codex'

    def test_ordinary_node_is_not_codex(self, tmp_path):
        script = tmp_path / 'server.js'
        script.write_text('')
        records = {
            10: self._record(10, 1, 'bash', 'bash'),
            11: self._record(11, 10, 'node', f'node {script}'),
        }
        assert hive._turn_process_agent(10, records) is None

    def test_native_codex_descendant_under_package_qualifies(self, tmp_path):
        binary = (tmp_path / 'node_modules/@openai/codex/vendor/bin/codex')
        binary.parent.mkdir(parents=True)
        binary.write_text('')
        records = {
            10: self._record(10, 1, 'bash', 'bash'),
            11: self._record(11, 10, str(binary), str(binary)),
        }
        assert hive._turn_process_agent(10, records) == 'codex'

    def test_child_tool_does_not_hide_claude_ancestor(self):
        records = {
            10: self._record(10, 1, 'bash', 'bash'),
            11: self._record(11, 10, 'claude', 'claude'),
            12: self._record(12, 11, 'python', 'python worker.py'),
        }
        assert hive._turn_process_agent(10, records) == 'claude'

    def test_two_agent_signatures_fail_closed(self, tmp_path):
        package = tmp_path / 'node_modules/@openai/codex/bin'
        package.mkdir(parents=True)
        entry = package / 'codex.js'
        entry.write_text('')
        records = {
            10: self._record(10, 1, 'bash', 'bash'),
            11: self._record(11, 10, 'claude', 'claude'),
            12: self._record(12, 10, 'node', f'node {entry}'),
        }
        assert hive._turn_process_agent(10, records) is None

    def test_malformed_snapshot_fails_closed(self):
        result = MagicMock(returncode=0, stdout='not-a-process-row\n')
        with patch.object(hive.subprocess, 'run', return_value=result):
            assert hive._turn_process_snapshot({'/dev/ttys001'}) is None


def _ssh_alias_stub(host):
    """Stand-in for `ssh -G`: one alias for github.com, other hosts as is."""
    return ('github.com' if host == 'github-someorg' else host), None


class TestTurnRoles:
    def test_role_command_writes_role_and_exact_pair_binding(self, tmp_path,
                                                               capsys):
        displayed = subprocess.CompletedProcess(
            [], 0, stdout=f'$3\t@1\t{tmp_path}\n', stderr='')
        written = subprocess.CompletedProcess([], 0, stdout='', stderr='')

        def fake_git(args, cwd=None, timeout=None):
            if args[:2] == ['rev-parse', '--show-toplevel']:
                return str(tmp_path)
            if args[:2] == ['rev-parse', '--abbrev-ref']:
                return 'feat/thing'
            return None

        with patch.object(hive.subprocess, 'run',
                          side_effect=[displayed, written]) as run, \
             patch.object(hive, '_git_out', side_effect=fake_git), \
             patch.object(hive, '_get_origin_url',
                          return_value='git@github.com:acme/widget'), \
             patch.object(hive, '_default_branch', return_value='main'), \
             patch.object(hive, '_tmux_turn_refresh', return_value=True):
            assert hive._tmux_role('reviewer')
        binding = hive._turn_pair_binding(
            ('git@github.com:acme/widget', 'feat/thing'))
        assert run.call_args_list[1].args[0][-1] == f'reviewer {binding}'
        assert 'Turn role declared: reviewer' in capsys.readouterr().out

    def test_role_clear_does_not_require_git_checkout(self, capsys):
        displayed = subprocess.CompletedProcess(
            [], 0, stdout='$3\t@1\t/not-a-repo\n', stderr='')
        written = subprocess.CompletedProcess([], 0, stdout='', stderr='')
        with patch.object(hive.subprocess, 'run',
                          side_effect=[displayed, written]) as run, \
             patch.object(hive, '_git_out') as git_out, \
             patch.object(hive, '_tmux_turn_refresh',
                          return_value=True) as refresh:
            assert hive._tmux_role('clear')
        git_out.assert_not_called()
        assert run.call_args_list[1].args[0][-1] == ''
        assert 'declaration cleared' in capsys.readouterr().out
        # The turn refresh targets the session by the id tmux reported, so
        # a session named `$work` is refreshed too (#73).
        assert run.call_args_list[0].args[0] == [
            'tmux', '-u', 'display-message', '-p',
            '#{session_id}\t#{window_id}\t#{pane_current_path}']
        refresh.assert_called_once_with('$3', print_line=False)

    def test_declaration_is_bound_to_exact_pair_key(self):
        key = ('git@github.com:acme/widget', 'feat/thing')
        value = f'reviewer {hive._turn_pair_binding(key)}'
        assert hive._turn_declared_role(value, key) == 'reviewer'
        assert hive._turn_declared_role(
            value, (key[0], 'feat/other')) is None

    @pytest.mark.parametrize(('oldest', 'expected'), [
        ('branch: Created from HEAD', 'implementer'),
        ('branch: Created from main', 'implementer'),
        ('branch: Created from origin/feat/thing', 'reviewer'),
    ])
    def test_derives_measured_reflog_shapes(self, tmp_path, oldest, expected):
        with patch.object(hive, '_git_out', return_value=f'newest\n{oldest}'):
            assert hive._derive_turn_role(
                tmp_path, 'git@github.com:acme/widget', 'feat/thing', 'main') \
                == expected

    def test_forgejo_fetched_shape_derives_reviewer(self, tmp_path):
        with patch.object(
                hive, '_git_out',
                return_value='branch: Created from origin/feat/thing'):
            assert hive._derive_turn_role(
                tmp_path, 'ssh://forgejo/acme/widget', 'feat/thing', 'main') \
                == 'reviewer'

    @pytest.mark.parametrize(('remote', 'dialect'), [
        ('git@github.com:acme/widget', 'gh'),
        ('https://github.com/acme/widget', 'gh'),
        ('git@github-someorg:someorg/widget', 'gh'),
        ('ssh://git@forgejo.home/acme/widget', 'fj'),
        ('git@notgithub.com:acme/widget', 'fj'),
    ])
    def test_pr_cli_selection_follows_the_resolved_remote_host(
            self, monkeypatch, remote, dialect):
        monkeypatch.setattr(hive, '_gh_org_config', ({}, None))
        monkeypatch.setattr(hive, '_forge_host_config', ({}, None))
        monkeypatch.setattr(hive, '_ssh_hostname', _ssh_alias_stub)
        assert hive._pr_cli_for_remote(remote)[0] == dialect

    @pytest.mark.parametrize(('remote', 'expected'), [
        ('git@github.com:acme/widget', 'reviewer'),
        ('git@github-someorg:someorg/widget', 'reviewer'),
        ('ssh://git@git.example.com/acme/widget', None),
    ])
    def test_github_fetch_shape_follows_the_resolved_remote_host(
            self, tmp_path, monkeypatch, remote, expected):
        monkeypatch.setattr(hive, '_forge_host_config', ({}, None))
        monkeypatch.setattr(hive, '_ssh_hostname', _ssh_alias_stub)
        fetched = 'fetch origin refs/pull/7/head:feat/thing: storing head'
        with patch.object(hive, '_git_out', return_value=fetched):
            assert hive._derive_turn_role(
                tmp_path, remote, 'feat/thing', 'main') == expected

    def test_gh_dialect_forge_host_fetch_shape_derives_reviewer(
            self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            hive, '_forge_host_config',
            ({'forge.example.com': {'command': 'myforge'}}, None))
        monkeypatch.setattr(
            hive, '_ssh_hostname',
            lambda host: ('forge.example.com', None)
            if host == 'forge-alias' else _ssh_alias_stub(host))
        fetched = 'fetch origin refs/pull/7/head:feat/thing: storing head'
        with patch.object(hive, '_git_out', return_value=fetched):
            assert hive._derive_turn_role(
                tmp_path, 'ssh://git@forge-alias/acme/widget',
                'feat/thing', 'main') == 'reviewer'

    def test_missing_reflog_does_not_latch(self, tmp_path):
        with patch.object(hive, '_git_out', return_value=None):
            assert hive._derive_turn_role(
                tmp_path, 'git@github.com:acme/widget', 'feat/thing', 'main') \
                is None

    def test_fresh_window_loses_derived_role_when_evidence_disappears(
            self, tmp_path):
        def window():
            return hive._TurnWindow(
                window_id='@1', index=1, pane_id='%1', pane_pid=10,
                pane_tty='ttys001', pane_path=str(tmp_path),
                pane_command='claude', activity=0)

        def git_out_with_reflog(args, cwd=None, timeout=None):
            if args[:2] == ['rev-parse', '--show-toplevel']:
                return str(tmp_path)
            if args[:2] == ['rev-parse', '--abbrev-ref']:
                return 'feat/thing'
            if args == ['rev-parse', 'HEAD']:
                return 'a' * 40
            if args[:2] == ['reflog', 'show']:
                return 'branch: Created from HEAD'
            return None

        records = {10: {'pid': 10, 'ppid': 1, 'tty': 'ttys001',
                        'comm': 'claude', 'args': 'claude'}}
        first = window()
        with patch.object(hive, '_git_out', side_effect=git_out_with_reflog), \
             patch.object(hive, '_get_origin_url',
                          return_value='git@github.com:acme/widget'), \
             patch.object(hive, '_default_branch', return_value='main'):
            hive._populate_turn_window(first, records)
        assert (first.role, first.role_source) == ('implementer', 'reflog')

        second = window()
        with patch.object(hive, '_git_out',
                          side_effect=lambda args, cwd=None, timeout=None:
                          None if args[:2] == ['reflog', 'show']
                          else git_out_with_reflog(args, cwd, timeout)), \
             patch.object(hive, '_get_origin_url',
                          return_value='git@github.com:acme/widget'), \
             patch.object(hive, '_default_branch', return_value='main'):
            hive._populate_turn_window(second, records)
        assert (second.role, second.role_source) == ('unknown', 'none')

    def test_branch_change_clears_stale_declaration(self, tmp_path):
        old_key = ('git@github.com:acme/widget', 'feat/old')
        window = hive._TurnWindow(
            window_id='@1', index=1, pane_id='%1', pane_pid=10,
            pane_tty='ttys001', pane_path=str(tmp_path),
            pane_command='claude', activity=0,
            declared=f'reviewer {hive._turn_pair_binding(old_key)}')
        records = {10: {'pid': 10, 'ppid': 1, 'tty': 'ttys001',
                        'comm': 'claude', 'args': 'claude'}}

        def fake_git(args, cwd=None, timeout=None):
            if args[:2] == ['rev-parse', '--show-toplevel']:
                return str(tmp_path)
            if args[:2] == ['rev-parse', '--abbrev-ref']:
                return 'feat/new'
            if args == ['rev-parse', 'HEAD']:
                return 'a' * 40
            return None

        with patch.object(hive, '_git_out', side_effect=fake_git), \
             patch.object(hive, '_get_origin_url',
                          return_value='git@github.com:acme/widget'), \
             patch.object(hive, '_default_branch', return_value='main'), \
             patch.object(hive, '_derive_turn_role', return_value=None):
            hive._populate_turn_window(window, records)
        assert window.clear_declaration is True
        assert window.role == 'unknown'

    @pytest.mark.parametrize(('branch', 'agent', 'expected_reason'), [
        ('HEAD', 'claude', 'incomplete git identity'),
        ('main', 'claude', 'default branch'),
        ('feat/thing', 'bash', 'no supported agent'),
    ])
    def test_detached_default_and_shell_windows_are_ineligible(
            self, tmp_path, branch, agent, expected_reason):
        window = hive._TurnWindow(
            window_id='@1', index=1, pane_id='%1', pane_pid=10,
            pane_tty='ttys001', pane_path=str(tmp_path),
            pane_command=agent, activity=0)
        records = {10: {'pid': 10, 'ppid': 1, 'tty': 'ttys001',
                        'comm': agent, 'args': agent}}

        def fake_git(args, cwd=None, timeout=None):
            if args[:2] == ['rev-parse', '--show-toplevel']:
                return str(tmp_path)
            if args[:2] == ['rev-parse', '--abbrev-ref']:
                return branch
            if args == ['rev-parse', 'HEAD']:
                return 'a' * 40
            return None

        with patch.object(hive, '_git_out', side_effect=fake_git), \
             patch.object(hive, '_get_origin_url',
                          return_value='git@github.com:acme/widget'), \
             patch.object(hive, '_default_branch', return_value='main'):
            hive._populate_turn_window(window, records)
        assert window.eligible is False
        assert window.reason == expected_reason

    def test_agent_start_and_exit_change_eligibility_on_successive_ticks(
            self, tmp_path):
        def window():
            return hive._TurnWindow(
                window_id='@1', index=1, pane_id='%1', pane_pid=10,
                pane_tty='ttys001', pane_path=str(tmp_path),
                pane_command='bash', activity=0)

        def fake_git(args, cwd=None, timeout=None):
            if args[:2] == ['rev-parse', '--show-toplevel']:
                return str(tmp_path)
            if args[:2] == ['rev-parse', '--abbrev-ref']:
                return 'feat/thing'
            if args == ['rev-parse', 'HEAD']:
                return 'a' * 40
            return None

        agent_records = {
            10: {'pid': 10, 'ppid': 1, 'tty': 'ttys001',
                 'comm': 'bash', 'args': 'bash'},
            11: {'pid': 11, 'ppid': 10, 'tty': 'ttys001',
                 'comm': 'claude', 'args': 'claude'},
        }
        shell_records = {10: agent_records[10]}
        started, exited = window(), window()
        with patch.object(hive, '_git_out', side_effect=fake_git), \
             patch.object(hive, '_get_origin_url',
                          return_value='git@github.com:acme/widget'), \
             patch.object(hive, '_default_branch', return_value='main'), \
             patch.object(hive, '_derive_turn_role', return_value=None):
            hive._populate_turn_window(started, agent_records)
            hive._populate_turn_window(exited, shell_records)
        assert started.eligible is True
        assert exited.eligible is False
        assert exited.reason == 'no supported agent'


class TestTurnPrivateCache:
    @pytest.mark.parametrize('mask', [0o000, 0o022])
    def test_modes_are_private_under_any_umask(self, tmp_path, mask):
        state = tmp_path / 'state/hive/turn'
        old_umask = os.umask(mask)
        try:
            with patch.object(hive, '_TURN_STATE_DIR', state):
                path = state / 'entry.json'
                assert hive._write_private_json(path, {'ok': True})
        finally:
            os.umask(old_umask)
        assert state.stat().st_mode & 0o777 == 0o700
        assert path.stat().st_mode & 0o777 == 0o600

    def test_closed_observation_expires_but_merged_receipt_does_not(self,
                                                                    tmp_path):
        key = ('git@github.com:acme/widget', 'feat/thing')
        heads = ('a' * 40,)
        with patch.object(hive, '_TURN_STATE_DIR', tmp_path / 'turn'):
            hive._save_turn_pr(
                key, heads, {'state': 'closed', 'head_sha': heads[0]}, 10)
            assert hive._cached_turn_pr(key, heads, 69.999)['state'] == 'closed'
            assert hive._cached_turn_pr(key, heads, 70) is None
            hive._save_turn_pr(
                key, heads, {'state': 'merged', 'head_sha': heads[0]}, 80)
            assert hive._cached_turn_pr(key, heads, 100000)['state'] == 'merged'

    def test_version_one_receipt_is_invalidated_before_forgejo_recheck(
            self, tmp_path):
        key = ('ssh://git@forgejo.home/acme/widget', 'feat/thing')
        heads = ('a' * 40,)
        with patch.object(hive, '_TURN_STATE_DIR', tmp_path / 'turn'):
            path = hive._turn_cache_path(key)
            hive._write_private_json(path, {
                'version': 1, 'pair': list(key),
                'merged_receipt': {
                    'state': 'merged', 'head_sha': heads[0], 'number': 9}})
            assert hive._cached_turn_pr(key, heads, 20) is None
            hive._save_turn_pr(
                key, heads, {'state': 'closed', 'head_sha': heads[0]}, 20)
            assert hive._cached_turn_pr(key, heads, 21)['state'] == 'closed'
            refreshed = json.loads(path.read_text())
            assert refreshed['version'] == hive._TURN_CACHE_VERSION == 2
            assert 'merged_receipt' not in refreshed

    def test_reopened_pr_replaces_closed_observation_at_same_head(self,
                                                                  tmp_path):
        key = ('git@github.com:acme/widget', 'feat/thing')
        heads = ('a' * 40,)
        with patch.object(hive, '_TURN_STATE_DIR', tmp_path / 'turn'):
            hive._save_turn_pr(
                key, heads, {'state': 'closed', 'head_sha': heads[0]}, 10)
            hive._save_turn_pr(
                key, heads, {'state': 'open', 'head_sha': heads[0]}, 71)
            assert hive._cached_turn_pr(key, heads, 72)['state'] == 'open'

    def test_head_advance_invalidates_receipt(self, tmp_path):
        key = ('git@github.com:acme/widget', 'feat/thing')
        with patch.object(hive, '_TURN_STATE_DIR', tmp_path / 'turn'):
            hive._save_turn_pr(
                key, ('a' * 40,),
                {'state': 'merged', 'head_sha': 'a' * 40}, 10)
            assert hive._cached_turn_pr(key, ('b' * 40,), 20) is None

    def test_manual_bust_preserves_only_merged_receipt(self, tmp_path):
        key = ('git@github.com:acme/widget', 'feat/thing')
        heads = ('a' * 40,)
        state = tmp_path / 'turn'
        with patch.object(hive, '_TURN_STATE_DIR', state):
            hive._save_turn_pr(
                key, heads, {'state': 'merged', 'head_sha': heads[0]}, 10)
            path = hive._turn_cache_path(key)
            data = json.loads(path.read_text())
            data['mutable'] = {'observed_at': 10, 'heads': list(heads),
                               'result': {'state': 'closed'}}
            hive._write_private_json(path, data)
            hive._bust_turn_mutable_cache()
            after = json.loads(path.read_text())
        assert 'mutable' not in after
        assert after['merged_receipt']['state'] == 'merged'

    def test_cache_never_persists_body_or_process_arguments(self, tmp_path):
        key = ('git@github.com:acme/widget', 'feat/thing')
        result = {
            'state': 'open', 'number': 7, 'title': 'A' * 100,
            'body': 'secret body', 'args': '--secret token',
            'comment': {'id': '1', 'classification': 'completion',
                        'first_line': 'B' * 100, 'body': 'raw body'},
        }
        with patch.object(hive, '_TURN_STATE_DIR', tmp_path / 'turn'):
            hive._save_turn_pr(key, ('a',), result, 10)
            text = hive._turn_cache_path(key).read_text()
        assert 'secret body' not in text
        assert '--secret' not in text
        assert 'raw body' not in text
        assert 'A' * 81 not in text
        assert 'B' * 81 not in text


class TestTurnPrLookup:
    @pytest.fixture(autouse=True)
    def _no_gh_org_config(self, monkeypatch):
        """Keep lookups off the real global git config and ssh config."""
        monkeypatch.setattr(hive, '_gh_org_config', ({}, None))
        monkeypatch.setattr(hive, '_forge_host_config', ({}, None))
        monkeypatch.setattr(hive, '_ssh_hostname', _ssh_alias_stub)

    @pytest.mark.parametrize(('pr', 'expected'), [
        ({'state': 'OPEN', 'merged': False,
          'mergedAt': '0001-01-01T00:00:00Z'}, 'open'),
        ({'state': 'CLOSED', 'merged': False,
          'mergedAt': '0001-01-01T00:00:00Z'}, 'closed'),
        ({'state': 'OPEN',
          'mergedAt': '0001-01-01T00:00:00+00:00'}, 'open'),
        ({'state': 'MERGED', 'merged': True,
          'mergedAt': '0001-01-01T00:00:00Z'}, 'merged'),
        ({'state': 'OPEN', 'mergedAt': None}, 'open'),
        ({'state': 'MERGED',
          'mergedAt': '2026-09-07T00:00:00Z'}, 'merged'),
        ({'state': 'OPEN', 'mergedAt': 'not-a-time'}, 'open'),
    ])
    def test_pr_state_normalizes_real_github_and_forgejo_shapes(
            self, pr, expected):
        assert hive._turn_pr_state(pr) == expected

    def test_cli_timeout_and_oversized_json_fail_closed(self, tmp_path):
        with patch.object(
                hive.subprocess, 'run',
                side_effect=subprocess.TimeoutExpired('gh', 1)):
            assert hive._run_turn_pr_cli(
                'gh', tmp_path, ['list'], time.monotonic() + 5) is None
        oversized = MagicMock(
            returncode=0, stdout=' ' * (hive._TURN_PR_JSON_MAX + 1))
        with patch.object(hive.subprocess, 'run', return_value=oversized):
            assert hive._run_turn_pr_cli(
                'gh', tmp_path, ['list'], time.monotonic() + 5) is None

    def test_open_pr_is_group_wide_across_mixed_heads(self, tmp_path):
        responses = [
            [{'number': 7, 'state': 'OPEN'}],
            {'number': 7, 'state': 'OPEN', 'title': 'Turn',
             'headRefOid': 'b' * 40,
             'comments': [{'id': 'c', 'createdAt': '2026-09-06T00:00:00Z',
                           'body': 'Addressed in `abcdef1`.'}]},
        ]
        with patch.object(hive, '_run_turn_pr_cli', side_effect=responses):
            result = hive._lookup_turn_pr(
                tmp_path, ('git@github.com:acme/widget', 'feat/thing'),
                ('a' * 40, 'b' * 40), time.monotonic() + 5)
        assert result['state'] == 'open'
        assert result['comment']['classification'] == 'completion'

    def test_forgejo_zero_merge_time_open_pr_remains_open(self, tmp_path):
        zero = '0001-01-01T00:00:00Z'
        responses = [
            [{'number': 1088, 'state': 'OPEN', 'merged': False,
              'mergedAt': zero}],
            {'number': 1088, 'state': 'OPEN', 'merged': False,
             'mergedAt': zero, 'headRefOid': 'b' * 40, 'comments': []},
        ]
        with patch.object(
                hive, '_run_turn_pr_cli', side_effect=responses) as run:
            result = hive._lookup_turn_pr(
                tmp_path, ('ssh://git@forgejo.home/infra/home-dc',
                           'adr-0111-digitalstorm-node'),
                ('a' * 40, 'b' * 40), time.monotonic() + 5)
        assert result['state'] == 'open'
        assert all(any('merged' in arg for arg in call.args[2])
                   for call in run.call_args_list)

    @pytest.mark.parametrize(('terminal', 'expected'), [
        ({'number': 7, 'state': 'MERGED', 'merged': True,
          'mergedAt': '2026-09-07T00:00:00Z',
          'headRefName': 'refs/pull/7/head', 'headRefOid': 'wanted'},
         'merged'),
        ({'number': 9, 'state': 'CLOSED', 'merged': False,
          'mergedAt': '0001-01-01T00:00:00Z',
          'headRefName': 'refs/pull/9/head', 'headRefOid': 'wanted'},
         'closed'),
    ])
    def test_forgejo_terminal_lookup_matches_sha_after_branch_deletion(
            self, tmp_path, terminal, expected):
        unrelated_open = {
            'number': 1088, 'state': 'OPEN', 'merged': False,
            'mergedAt': '0001-01-01T00:00:00Z', 'headRefOid': 'elsewhere'}
        with patch.object(
                hive, '_run_turn_pr_cli',
                side_effect=[[], [unrelated_open, terminal]]) as run:
            result = hive._lookup_turn_pr(
                tmp_path, ('ssh://git@forgejo.home/acme/widget',
                           'feat/deleted'),
                ('wanted',), time.monotonic() + 5)
        assert result['state'] == expected
        terminal_args = run.call_args_list[1].args[2]
        assert '--head' not in terminal_args
        assert any('merged' in arg for arg in terminal_args)

    def test_forgejo_multiple_prs_at_same_sha_is_unknown(self, tmp_path):
        matches = [
            {'number': number, 'state': 'MERGED', 'merged': True,
             'headRefOid': 'wanted'}
            for number in (7, 8)]
        with patch.object(
                hive, '_run_turn_pr_cli', side_effect=[[], matches]):
            result = hive._lookup_turn_pr(
                tmp_path, ('ssh://git@forgejo.home/acme/widget',
                           'feat/deleted'),
                ('wanted',), time.monotonic() + 5)
        assert result == {
            'state': 'unknown', 'reason': 'multiple PRs at local HEAD'}

    def test_multiple_open_prs_are_unknown(self, tmp_path):
        with patch.object(hive, '_run_turn_pr_cli', return_value=[{}, {}]):
            result = hive._lookup_turn_pr(
                tmp_path, ('git@github.com:acme/widget', 'feat/thing'),
                ('a',), time.monotonic() + 5)
        assert result == {'state': 'unknown', 'reason': 'multiple open PRs'}

    def test_no_open_pr_with_mixed_heads_is_unknown(self, tmp_path):
        run = MagicMock(return_value=[])
        with patch.object(hive, '_run_turn_pr_cli', run):
            result = hive._lookup_turn_pr(
                tmp_path, ('git@github.com:acme/widget', 'feat/thing'),
                ('a', 'b'), time.monotonic() + 5)
        assert result['reason'] == 'mixed local HEADs'
        assert run.call_count == 1

    def test_full_nonmatching_terminal_page_is_unknown(self, tmp_path):
        responses = [[], [
            {'number': i, 'state': 'CLOSED', 'headRefOid': str(i)}
            for i in range(hive._TURN_TERMINAL_LIMIT)]]
        with patch.object(hive, '_run_turn_pr_cli', side_effect=responses):
            result = hive._lookup_turn_pr(
                tmp_path, ('git@github.com:acme/widget', 'feat/thing'),
                ('wanted',), time.monotonic() + 5)
        assert result['reason'] == 'terminal history truncated'

    def test_short_nonmatching_terminal_page_proves_none(self, tmp_path):
        with patch.object(
                hive, '_run_turn_pr_cli', side_effect=[[], []]) as run:
            result = hive._lookup_turn_pr(
                tmp_path, ('git@github.com:acme/widget', 'feat/thing'),
                ('wanted',), time.monotonic() + 5)
        assert result == {'state': 'none'}
        assert run.call_args_list[1].args[2][-2:] == [
            '--search', 'sort:updated-desc']

    @pytest.mark.parametrize(('state', 'merged_at', 'expected'), [
        ('CLOSED', None, 'closed'),
        ('MERGED', '2026-09-06T00:00:00Z', 'merged'),
    ])
    def test_terminal_state_must_match_shared_head(self, tmp_path, state,
                                                   merged_at, expected):
        terminal = {'number': 7, 'state': state, 'headRefOid': 'wanted',
                    'mergedAt': merged_at}
        with patch.object(hive, '_run_turn_pr_cli',
                          side_effect=[[], [terminal]]):
            result = hive._lookup_turn_pr(
                tmp_path, ('git@github.com:acme/widget', 'feat/thing'),
                ('wanted',), time.monotonic() + 5)
        assert result['state'] == expected
        assert result['head_sha'] == 'wanted'

    def test_github_lookup_runs_the_owners_configured_program(
            self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            hive, '_gh_org_config', ({'someorg': 'ghsomeorg'}, None))
        with patch.object(
                hive, '_run_turn_pr_cli', side_effect=[[], []]) as run:
            result = hive._lookup_turn_pr(
                tmp_path, ('git@github-someorg:SomeOrg/widget', 'feat/thing'),
                ('wanted',), time.monotonic() + 5)
        assert result == {'state': 'none'}
        assert [c.args[0] for c in run.call_args_list] == ['ghsomeorg'] * 2
        assert run.call_args_list[1].args[2][-2:] == [
            '--search', 'sort:updated-desc']

    def test_unreadable_gh_org_config_fails_with_gits_text(
            self, tmp_path, monkeypatch):
        error = 'fatal: bad config line 3 in file /cfg/gitconfig'
        monkeypatch.setattr(hive, '_gh_org_config', ({}, error))
        with patch.object(hive, '_run_turn_pr_cli') as run:
            result = hive._lookup_turn_pr(
                tmp_path, ('git@github.com:someorg/widget', 'feat/thing'),
                ('wanted',), time.monotonic() + 5)
        run.assert_not_called()
        assert result['state'] == 'unknown'
        assert error in result['reason']
        assert result['_cacheable'] is False

    def test_forgejo_lookup_ignores_a_broken_gh_org_config(
            self, tmp_path, monkeypatch):
        monkeypatch.setattr(hive, '_gh_org_config', ({}, 'fatal: broken'))
        with patch.object(
                hive, '_run_turn_pr_cli', side_effect=[[], []]) as run:
            result = hive._lookup_turn_pr(
                tmp_path, ('ssh://git@git.example.com/acme/widget',
                           'feat/thing'),
                ('wanted',), time.monotonic() + 5)
        assert result == {'state': 'none'}
        assert {c.args[0] for c in run.call_args_list} == {'fj'}

    def test_forge_host_lookup_runs_the_configured_program(
            self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            hive, '_forge_host_config',
            ({'forge.example.com': {'command': 'myforge'}}, None))
        monkeypatch.setattr(
            hive, '_ssh_hostname',
            lambda host: ('forge.example.com', None)
            if host == 'forge-alias' else _ssh_alias_stub(host))
        with patch.object(
                hive, '_run_turn_pr_cli', side_effect=[[], []]) as run:
            result = hive._lookup_turn_pr(
                tmp_path, ('ssh://git@forge-alias/acme/widget', 'feat/thing'),
                ('wanted',), time.monotonic() + 5)
        assert result == {'state': 'none'}
        assert [c.args[0] for c in run.call_args_list] == ['myforge'] * 2
        assert run.call_args_list[1].args[2][-2:] == [
            '--search', 'sort:updated-desc']

    def test_unreadable_forge_host_config_fails_with_gits_text(
            self, tmp_path, monkeypatch):
        error = 'fatal: bad config line 9 in file /cfg/gitconfig'
        monkeypatch.setattr(hive, '_forge_host_config', ({}, error))
        with patch.object(hive, '_run_turn_pr_cli') as run:
            result = hive._lookup_turn_pr(
                tmp_path, ('https://forge.example.com/acme/widget',
                           'feat/thing'),
                ('wanted',), time.monotonic() + 5)
        run.assert_not_called()
        assert result['state'] == 'unknown'
        assert error in result['reason']
        assert result['_cacheable'] is False

    def test_lookup_failure_is_unknown_and_not_cacheable(self, tmp_path):
        with patch.object(hive, '_run_turn_pr_cli', return_value=None):
            result = hive._lookup_turn_pr(
                tmp_path, ('git@github.com:acme/widget', 'feat/thing'),
                ('a',), time.monotonic() + 5)
        assert result['state'] == 'unknown'
        assert result['_cacheable'] is False


def _turn_window(index, role='unknown', activity=0):
    return hive._TurnWindow(
        window_id=f'@{index}', index=index, pane_id=f'%{index}', pane_pid=index,
        pane_tty=f'ttys{index:03}', pane_path=f'/repo-{index}',
        pane_command='agent', activity=activity, role=role,
        role_source='reflog', eligible=True)


class TestTurnBatonRule:
    def _pair(self, now=100):
        return [_turn_window(1, 'implementer', now - 60),
                _turn_window(2, 'reviewer', now - 50)]

    @pytest.mark.parametrize(('classification', 'target', 'glyph', 'verb'), [
        ('approve', '@1', '✓', 'merge pr'),
        ('changes requested', '@1', '▶', 'address review feedback'),
        ('no new delta', '@1', '▶', 'address review feedback'),
        ('completion', '@2', '▶', 're-review'),
    ])
    def test_comment_handoffs_target_the_role(self, classification, target,
                                              glyph, verb):
        windows = self._pair()
        decision = hive._decide_turn(
            windows, {'state': 'open',
                      'comment': {'classification': classification}}, 100)
        assert decision['target'] == target
        assert decision['suffixes'][target] == glyph
        assert decision['verb'] == verb

    def test_named_question_flag_defaults_off_and_outranks_comments(self):
        windows = self._pair()
        assert all(window.question is False for window in windows)
        windows[0].question = True
        decision = hive._decide_turn(
            windows, {'state': 'open',
                      'comment': {'classification': 'completion'}}, 100)
        assert decision['target'] == '@1'
        assert decision['suffixes'] == {'@1': '?', '@2': ''}

    @pytest.mark.parametrize('state', ['closed', 'merged'])
    def test_terminal_state_outranks_shape_and_comments(self, state):
        windows = [_turn_window(1), _turn_window(2), _turn_window(3)]
        decision = hive._decide_turn(
            windows, {'state': state,
                      'comment': {'classification': 'completion'}}, 100)
        assert set(decision['suffixes'].values()) == {'↩'}
        assert decision['verb'] == 'put back'

    def test_unrecognized_latest_comment_is_unknown(self):
        decision = hive._decide_turn(
            self._pair(), {'state': 'open',
                           'comment': {'classification': 'unrecognized'}}, 100)
        assert set(decision['suffixes'].values()) == {''}
        assert decision['reason'] == 'unrecognized handoff'

    def test_active_pair_without_comments_has_no_glyph(self):
        windows = self._pair()
        windows[0].activity = 95
        decision = hive._decide_turn(windows, {'state': 'none'}, 100)
        assert set(decision['suffixes'].values()) == {''}
        assert decision['reason'] == 'active'

    def test_quiet_pair_targets_the_earlier_quiet_since(self):
        decision = hive._decide_turn(self._pair(), {'state': 'none'}, 100)
        assert decision['target'] == '@1'
        assert decision['suffixes']['@1'] == '▶'

    def test_equal_quiet_since_is_unknown(self):
        windows = self._pair()
        windows[1].activity = windows[0].activity
        decision = hive._decide_turn(windows, {'state': 'none'}, 100)
        assert decision['reason'] == 'equal quiet-since'

    def test_singleton_only_targets_its_own_role(self):
        reviewer = [_turn_window(2, 'reviewer')]
        completion = hive._decide_turn(
            reviewer, {'state': 'open',
                       'comment': {'classification': 'completion'}}, 100)
        approval = hive._decide_turn(
            reviewer, {'state': 'open',
                       'comment': {'classification': 'approve'}}, 100)
        assert completion['suffixes']['@2'] == '▶'
        assert approval['reason'] == 'next: implementer — no window'

    def test_duplicate_roles_and_three_windows_are_malformed(self):
        duplicate = [_turn_window(1, 'reviewer'), _turn_window(2, 'reviewer')]
        three = self._pair() + [_turn_window(3, 'implementer')]
        assert hive._turn_group_shape(duplicate) == 'malformed'
        assert hive._turn_group_shape(three) == 'malformed'
        for windows in (duplicate, three):
            decision = hive._decide_turn(
                windows, {'state': 'open',
                          'comment': {'classification': 'completion'}}, 100)
            assert decision['reason'] == 'malformed group'

    def test_unknown_pr_state_clears_all_glyphs(self):
        decision = hive._decide_turn(
            self._pair(), {'state': 'unknown', 'reason': 'lookup failed'}, 100)
        assert set(decision['suffixes'].values()) == {''}
        assert decision['reason'] == 'lookup failed'


class TestTurnProducerBoundary:
    def test_collects_existing_turn_outputs_for_delta_writes(self):
        row = [
            '@1', '1', '%1', '10', 'ttys001', '/workspace', 'node', '100',
            'reviewer binding', 'Codex', '▶', 'reviewer', 'declared',
            '2:re-review']

        def listed(cmd, **kw):
            return subprocess.CompletedProcess(
                cmd, 0, stdout=_tmux_listing(cmd, [row]), stderr='')

        with patch.object(hive.subprocess, 'run', side_effect=listed):
            windows = hive._collect_turn_windows('hive-0')
        assert windows is not None
        assert len(windows) == 1
        window = windows[0]
        assert (window.current_suffix, window.current_role,
                window.current_role_source, window.current_target) == (
                    '▶', 'reviewer', 'declared', '2:re-review')

    def test_unchanged_turn_outputs_do_not_mutate_tmux(self):
        window = _turn_window(1, 'reviewer')
        window.current_suffix = '▶'
        window.current_role = 'reviewer'
        window.current_role_source = window.role_source
        window.current_target = '1:re-review'
        with patch.object(hive.subprocess, 'run') as run:
            hive._set_turn_window_options(window, '▶', '1:re-review')
        run.assert_not_called()

    def test_writes_only_changed_outputs_and_stale_declaration(self):
        window = _turn_window(1, 'reviewer')
        window.current_suffix = '▶'
        window.current_role = 'reviewer'
        window.current_role_source = window.role_source
        window.current_target = '1:re-review'
        window.declared = 'reviewer stale-binding'
        window.clear_declaration = True
        written = subprocess.CompletedProcess([], 0, stdout='', stderr='')
        with patch.object(
                hive.subprocess, 'run', return_value=written) as run:
            hive._set_turn_window_options(window, '', '2:put back')
        assert [entry.args[0][-2:] for entry in run.call_args_list] == [
            ['@hive_turn_suffix', ''],
            ['@hive_turn_target', '2:put back'],
            ['@hive_turn_role_declared', ''],
        ]
        assert window.declared == ''

    def test_groups_same_branch_by_normalized_remote_and_handles_no_pr_pair(
            self, tmp_path):
        first = _turn_window(1, 'implementer', activity=10)
        second = _turn_window(2, 'reviewer', activity=20)
        other = _turn_window(3, 'implementer', activity=30)
        for window in (first, second, other):
            window.branch = 'feat/thing'
            window.head = 'a' * 40
            window.workspace = tmp_path
        first.remote = second.remote = 'git@github.com:acme/widget'
        other.remote = 'git@github.com:elsewhere/widget'

        def no_prs(groups, started, now):
            return {key: {'state': 'none'} for key in groups}

        with patch.object(hive, '_collect_turn_windows',
                          return_value=[first, second, other]), \
             patch.object(hive, '_turn_process_snapshot', return_value={}), \
             patch.object(hive, '_populate_turn_window'), \
             patch.object(hive, '_resolve_turn_prs', side_effect=no_prs):
            snapshot = hive._build_turn_session('hive-0', now=100)
        assert snapshot is not None
        assert len(snapshot['groups']) == 2
        pair_key = (first.remote, first.branch)
        assert snapshot['groups'][pair_key] == [first, second]
        assert snapshot['decisions'][pair_key]['target'] == '@1'

    def test_applies_outputs_to_every_window_and_clears_ineligible(self):
        first = _turn_window(1, 'implementer')
        second = _turn_window(2, 'reviewer')
        inactive = _turn_window(3)
        inactive.eligible = False
        inactive.reason = 'default branch'
        key = ('remote', 'branch')
        first.remote = second.remote = key[0]
        first.branch = second.branch = key[1]
        snapshot = {
            'windows': [first, second, inactive],
            'groups': {key: [first, second]},
            'decisions': {key: {
                'suffixes': {'@1': '▶', '@2': ''}, 'target': '@1',
                'verb': 'address review feedback', 'kind': 'changes requested',
                'reason': ''}},
        }
        with patch.object(hive, '_set_turn_window_options') as write:
            hive._apply_turn_session(snapshot)
        assert write.call_count == 3
        write.assert_any_call(first, '▶', '1:address review feedback')
        write.assert_any_call(second, '', '1:address review feedback')
        write.assert_any_call(inactive, '', '')

    def test_deadline_marks_every_unfinished_key_unknown(self, tmp_path):
        key1 = ('one', 'branch')
        key2 = ('two', 'branch')
        groups = {}
        for key, index in ((key1, 1), (key2, 2)):
            window = _turn_window(index, 'implementer')
            window.remote, window.branch, window.head = key[0], key[1], 'a'
            window.workspace = tmp_path
            groups[key] = [window]

        gate = __import__('threading').Event()

        def blocked(*args):
            gate.wait(0.2)
            return {'state': 'none'}

        with patch.object(hive, '_cached_turn_pr', return_value=None), \
             patch.object(hive, '_lookup_turn_pr', side_effect=blocked), \
             patch.object(hive, '_TURN_PRODUCER_DEADLINE', 0):
            resolved = hive._resolve_turn_prs(
                groups, time.monotonic(), time.time())
        gate.set()
        assert {result['reason'] for result in resolved.values()} \
            == {'producer deadline'}

    def test_turn_refresh_rewrites_both_windows_without_selection_event(self):
        first = _turn_window(1, 'implementer')
        second = _turn_window(2, 'reviewer')
        key = ('remote', 'branch')
        first.remote = second.remote = key[0]
        first.branch = second.branch = key[1]
        snapshot = {
            'session': 'hive-0', 'windows': [first, second],
            'groups': {key: [first, second]},
            'prs': {key: {'state': 'open', 'number': 7}},
            'decisions': {key: {
                'suffixes': {'@1': '', '@2': '▶'}, 'target': '@2',
                'verb': 're-review', 'kind': 'completion', 'reason': ''}},
        }
        with patch.object(hive, '_build_turn_session', return_value=snapshot), \
             patch.object(hive, '_set_turn_window_options') as write, \
             patch.object(hive, '_set_turn_session_line') as set_line:
            assert hive._tmux_turn_refresh('hive-0')
        assert write.call_count == 2
        set_line.assert_called_once_with('hive-0', '1⇄2 #7 ▶2')

    def test_if_idle_refresh_skips_when_selection_refresh_is_running(self):
        with patch.object(hive, '_acquire_turn_refresh_lock',
                          return_value=None), \
             patch.object(hive, '_build_turn_session') as build:
            assert hive._tmux_turn_refresh('hive-0', if_idle=True)
        build.assert_not_called()

    def test_selection_lock_is_per_session_and_nonblocking(self, tmp_path):
        state_dir = tmp_path / 'turn'
        with patch.object(hive, '_TURN_STATE_DIR', state_dir):
            first = hive._acquire_turn_refresh_lock('hive-0')
            duplicate = hive._acquire_turn_refresh_lock('hive-0')
            other = hive._acquire_turn_refresh_lock('hive-1')
        try:
            assert first is not None
            assert duplicate is None
            assert other is not None
        finally:
            if first is not None:
                os.close(first)
            if other is not None:
                os.close(other)
        assert all(path.stat().st_mode & 0o777 == 0o600
                   for path in state_dir.glob('refresh-*.lock'))

    def test_if_idle_refresh_releases_its_session_lock(self):
        with patch.object(hive, '_acquire_turn_refresh_lock',
                          return_value=23), \
             patch.object(hive, '_build_turn_session', return_value=None), \
             patch.object(hive.os, 'close') as close:
            assert not hive._tmux_turn_refresh('hive-0', if_idle=True)
        close.assert_called_once_with(23)

    def test_unchanged_pair_line_does_not_mutate_tmux(self):
        shown = subprocess.CompletedProcess(
            [], 0, stdout='1⇄2 #7 ▶2\n', stderr='')
        with patch.object(
                hive.subprocess, 'run', return_value=shown) as run:
            hive._set_turn_session_line('$3', '1⇄2 #7 ▶2')
        run.assert_called_once_with(
            ['tmux', '-u', 'show-option', '-t', '$3', '-v',
             '@hive_turn_pair_line'], capture_output=True, text=True)

    def test_changed_pair_line_updates_session_option(self):
        shown = subprocess.CompletedProcess(
            [], 0, stdout='old\n', stderr='')
        written = subprocess.CompletedProcess([], 0, stdout='', stderr='')
        with patch.object(
                hive.subprocess, 'run', side_effect=(shown, written)) as run:
            hive._set_turn_session_line('$3', '1⇄2 #7 ▶2')
        assert run.call_args_list[-1].args[0] == [
            'tmux', 'set-option', '-t', '$3',
            '@hive_turn_pair_line', '1⇄2 #7 ▶2']

    def test_terminal_tick_clears_bound_declarations(self):
        first = _turn_window(1, 'implementer')
        second = _turn_window(2, 'reviewer')
        key = ('remote', 'branch')
        for window in (first, second):
            window.remote, window.branch, window.head = key[0], key[1], 'a'
            window.declared = f'{window.role} {hive._turn_pair_binding(key)}'
        with patch.object(hive, '_collect_turn_windows',
                          return_value=[first, second]), \
             patch.object(hive, '_turn_process_snapshot', return_value={}), \
             patch.object(hive, '_populate_turn_window'), \
             patch.object(hive, '_resolve_turn_prs',
                          return_value={key: {'state': 'merged'}}):
            snapshot = hive._build_turn_session('hive-0', now=100)
        assert snapshot is not None
        assert all(window.clear_declaration for window in snapshot['windows'])

    @pytest.mark.parametrize('name', ['hive-0', '$work'])
    def test_pairs_popup_names_handoff_liveness_and_sanitizes_remote_text(
            self, capsys, name):
        # backtick+p passes the session's id; the popup shows its name
        # (#73), even one tmux could not target, like `$work`.
        first = _turn_window(1, 'implementer', activity=95)
        second = _turn_window(2, 'reviewer', activity=40)
        key = ('remote', 'branch')
        first.remote = second.remote = key[0]
        first.branch = second.branch = key[1]
        snapshot = {
            'session': '$3', 'observed_at': 100,
            'windows': [first, second], 'groups': {key: [first, second]},
            'prs': {key: {
                'state': 'open', 'number': 7, 'title': 'Safe\x1b[31m title',
                'comment': {
                    'classification': 'completion',
                    'first_line': 'Pushed\x07 abcdef1',
                    'created_at': '1970-01-01T00:01:30Z'}}},
            'decisions': {key: {
                'suffixes': {'@1': '', '@2': '▶'}, 'target': '@2',
                'verb': 're-review', 'kind': 'completion', 'reason': ''}},
        }
        with patch.object(hive, '_tmux_session',
                          return_value=('$3', name)) as found, \
             patch.object(hive, '_build_turn_session',
                          return_value=snapshot) as build, \
             patch.object(hive, '_apply_turn_session'), \
             patch.object(hive, '_set_turn_session_line') as set_line:
            assert hive._tmux_pairs('$3')
        found.assert_called_once_with('$3')
        build.assert_called_once_with('$3')
        set_line.assert_called_once_with('$3', '1⇄2 #7 ▶2')
        output = capsys.readouterr().out
        assert output.startswith(f'Turn pairs in {name}\n')
        assert '\x1b' not in output and '\x07' not in output
        assert 'handoff 1:implementer completion (10s ago)' in output
        assert '1:active (output 5s ago)' in output
        assert '2:quiet since 1m ago' in output


# --- git-sync indicator ------------------------------------------------------


class TestGitSync:
    def _run(self, tmp_path, behind, ahead, capsys):
        repo = tmp_path / 'repo'
        repo.mkdir()

        def fake_git_out(args, cwd=None):
            if args[:2] == ['rev-parse', '--show-toplevel']:
                return str(repo)
            if args == ['rev-parse', '--abbrev-ref', '@{upstream}']:
                return 'origin/main'
            if args[:2] == ['rev-list', '--count']:
                return f'{behind}\t{ahead}'
            return None

        # Marker is fresh so no background fetch is launched.
        marker = tmp_path / 'hive-tmux'
        marker.mkdir()
        (marker / f".fetch{str(repo.resolve()).replace('/', '_')}").write_text(
            str(time.time()))
        with patch.object(hive, '_TMUX_DIR', marker), \
             patch.object(hive, '_git_out', side_effect=fake_git_out):
            hive._tmux_git_sync(str(repo))
        return capsys.readouterr().out

    def test_in_sync_prints_nothing(self, tmp_path, capsys):
        assert self._run(tmp_path, 0, 0, capsys) == ''

    def test_behind_only(self, tmp_path, capsys):
        assert '↓3' in self._run(tmp_path, 3, 0, capsys)

    def test_ahead_only(self, tmp_path, capsys):
        assert '↑2' in self._run(tmp_path, 0, 2, capsys)

    def test_ahead_and_behind(self, tmp_path, capsys):
        out = self._run(tmp_path, 3, 2, capsys)
        assert '↑2' in out and '↓3' in out

    def test_no_upstream_prints_nothing(self, tmp_path, capsys):
        repo = tmp_path / 'repo'
        repo.mkdir()

        def fake_git_out(args, cwd=None):
            if args[:2] == ['rev-parse', '--show-toplevel']:
                return str(repo)
            return None  # no upstream

        with patch.object(hive, '_TMUX_DIR', tmp_path / 'hive-tmux'), \
             patch.object(hive, '_git_out', side_effect=fake_git_out):
            hive._tmux_git_sync(str(repo))
        assert capsys.readouterr().out == ''

    def _setup_sync_repo(self, tmp_path, behind=3, ahead=0):
        repo = tmp_path / 'repo'
        repo.mkdir()
        tmux_dir = tmp_path / 'hive-tmux'

        def fake_git_out(args, cwd=None):
            if args[:2] == ['rev-parse', '--show-toplevel']:
                return str(repo)
            if args == ['rev-parse', '--abbrev-ref', '@{upstream}']:
                return 'origin/main'
            if args[:2] == ['rev-list', '--count']:
                return f'{behind}\t{ahead}'
            return None

        return repo, tmux_dir, fake_git_out

    @pytest.mark.parametrize('idle_seconds', [0, 60, 300])
    def test_active_client_triggers_background_fetch(
            self, tmp_path, capsys, idle_seconds):
        repo, tmux_dir, fake_git_out = self._setup_sync_repo(
            tmp_path, behind=3, ahead=1)
        now = 1_700_000_000.0
        activity = str(int(now - idle_seconds))
        with patch.object(hive, '_TMUX_DIR', tmux_dir), \
             patch.object(hive, '_git_out', side_effect=fake_git_out), \
             patch.object(hive, '_appearance_mode', return_value='night'), \
             patch.object(hive.time, 'time', return_value=now), \
             patch.object(hive.subprocess, 'Popen') as popen:
            hive._tmux_git_sync(str(repo), client_activity=activity)
        out = capsys.readouterr().out
        assert '↑1↓3' in out
        popen.assert_called_once_with(
            ['git', '-C', str(repo), 'fetch', '--quiet'],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        marker = tmux_dir / f".fetch{str(repo.resolve()).replace('/', '_')}"
        assert marker.is_file()
        assert float(marker.read_text()) == now

    def test_active_client_respects_fetch_interval(self, tmp_path, capsys):
        repo, tmux_dir, fake_git_out = self._setup_sync_repo(
            tmp_path, behind=2, ahead=0)
        now = 1_700_000_000.0
        tmux_dir.mkdir()
        marker = tmux_dir / f".fetch{str(repo.resolve()).replace('/', '_')}"
        marker.write_text(str(now - 60))
        with patch.object(hive, '_TMUX_DIR', tmux_dir), \
             patch.object(hive, '_git_out', side_effect=fake_git_out), \
             patch.object(hive, '_appearance_mode', return_value='night'), \
             patch.object(hive.time, 'time', return_value=now), \
             patch.object(hive.subprocess, 'Popen') as popen:
            hive._tmux_git_sync(str(repo), client_activity=now - 10)
        assert '↓2' in capsys.readouterr().out
        popen.assert_not_called()

    @pytest.mark.parametrize('idle_seconds', [301, 3600])
    def test_idle_client_skips_fetch_but_prints_cached_counts(
            self, tmp_path, capsys, idle_seconds):
        repo, tmux_dir, fake_git_out = self._setup_sync_repo(
            tmp_path, behind=3, ahead=0)
        now = 1_700_000_000.0
        with patch.object(hive, '_TMUX_DIR', tmux_dir), \
             patch.object(hive, '_git_out', side_effect=fake_git_out), \
             patch.object(hive, '_appearance_mode', return_value='night'), \
             patch.object(hive.time, 'time', return_value=now), \
             patch.object(hive.subprocess, 'Popen') as popen:
            hive._tmux_git_sync(str(repo), client_activity=now - idle_seconds)
        assert '↓3' in capsys.readouterr().out
        popen.assert_not_called()
        assert not tmux_dir.exists()

    def test_resumes_fetch_when_client_becomes_active_again(
            self, tmp_path, capsys):
        repo, tmux_dir, fake_git_out = self._setup_sync_repo(
            tmp_path, behind=1, ahead=0)
        now = 1_700_000_000.0
        with patch.object(hive, '_TMUX_DIR', tmux_dir), \
             patch.object(hive, '_git_out', side_effect=fake_git_out), \
             patch.object(hive, '_appearance_mode', return_value='night'), \
             patch.object(hive.time, 'time', return_value=now), \
             patch.object(hive.subprocess, 'Popen') as popen:
            # Overnight: client has been idle for 2 hours -> skipped.
            hive._tmux_git_sync(str(repo), client_activity=now - 7200)
            assert '↓1' in capsys.readouterr().out
            popen.assert_not_called()

            # Morning: client receives input -> immediately fetches.
            hive._tmux_git_sync(str(repo), client_activity=now - 5)
            assert '↓1' in capsys.readouterr().out
            popen.assert_called_once()

    @pytest.mark.parametrize('bad_activity', [
        None, '', '   ', 'not-a-number', '0', '-5', 'nan', 'inf', '-inf',
        True, False,
    ])
    def test_missing_or_unparseable_client_activity_skips_fetch(
            self, tmp_path, capsys, bad_activity):
        repo, tmux_dir, fake_git_out = self._setup_sync_repo(
            tmp_path, behind=0, ahead=2)
        now = 1_700_000_000.0
        with patch.object(hive, '_TMUX_DIR', tmux_dir), \
             patch.object(hive, '_git_out', side_effect=fake_git_out), \
             patch.object(hive, '_appearance_mode', return_value='night'), \
             patch.object(hive.time, 'time', return_value=now), \
             patch.object(hive.subprocess, 'Popen') as popen:
            hive._tmux_git_sync(str(repo), client_activity=bad_activity)
        assert '↑2' in capsys.readouterr().out
        popen.assert_not_called()
        assert not tmux_dir.exists()

    def test_tmux_client_activity_returns_most_recent_client(self):
        with patch.object(
                hive, '_tmux_rows',
                return_value=[['1700000100'], ['1700000500'], ['bad']]) as rows:
            assert hive._tmux_client_activity('$3') == 1700000500.0
        rows.assert_called_once_with(
            ['list-clients', '-t', '$3'], ['#{client_activity}'])

    @pytest.mark.parametrize('raw_rows', [None, [], [['']], [['nope']]])
    def test_tmux_client_activity_returns_none_when_unavailable(
            self, raw_rows):
        with patch.object(hive, '_tmux_rows', return_value=raw_rows):
            assert hive._tmux_client_activity('$3') is None

    def test_tmux_client_activity_without_session_lists_all_clients(self):
        with patch.object(
                hive, '_tmux_rows', return_value=[['1700000200']]) as rows:
            assert hive._tmux_client_activity() == 1700000200.0
        rows.assert_called_once_with(['list-clients'], ['#{client_activity}'])


# --- cmd_tmux dispatch -------------------------------------------------------


class TestCmdTmuxDispatch:
    def _args(self, **kw):
        ns = MagicMock()
        for k, v in kw.items():
            setattr(ns, k, v)
        return ns

    def test_label_window_action_routes(self):
        # A config written before #73 passes the pane's directory.
        args = self._args(tmux_action='label-window',
                          pane_path='/x', window_id='@1', new=False)
        with patch.object(hive, '_tmux_label_window') as fn, \
             patch.object(hive, '_tmux_value') as value:
            hive.cmd_tmux(args)
        fn.assert_called_once_with('/x', '@1')
        value.assert_not_called()

    @pytest.mark.parametrize('new', [False, True])
    def test_label_window_reads_the_directory_of_the_window_it_is_given(
            self, new):
        # The hooks pass only the window's id; hive reads its pane's
        # directory from tmux, never through a shell (#73).
        args = self._args(tmux_action='label-window',
                          pane_path=None, window_id='@1', new=new)
        where = '/x\ny\tz/{a,b} $(false)'
        with patch.object(hive, '_tmux_label_window') as fn, \
             patch.object(hive, '_tmux_value', return_value=where) as value:
            hive.cmd_tmux(args)
        value.assert_called_once_with(
            '@1', hive._TMUX_NEW_PANE_PATH if new else hive._TMUX_PANE_PATH)
        fn.assert_called_once_with(where, '@1')

    def test_refresh_labels_action_routes(self):
        args = self._args(tmux_action='refresh-labels', session='$1')
        with patch.object(hive, '_tmux_refresh_labels', return_value=True) as fn:
            hive.cmd_tmux(args)
        fn.assert_called_once_with('$1')

    def test_refresh_labels_action_propagates_failure(self):
        args = self._args(tmux_action='refresh-labels', session='missing')
        with patch.object(
                hive, '_tmux_refresh_labels', return_value=False), \
             pytest.raises(SystemExit) as exc:
            hive.cmd_tmux(args)
        assert exc.value.code == 1

    def test_turn_refresh_action_routes_with_cache_bust(self):
        args = self._args(tmux_action='turn-refresh', session='infra-0',
                          bust_cache=True, if_idle=False)
        with patch.object(hive, '_tmux_turn_refresh', return_value=True) as fn:
            hive.cmd_tmux(args)
        fn.assert_called_once_with(
            'infra-0', bust_cache=True, if_idle=False)

    def test_turn_refresh_action_routes_selection_single_flight(self):
        args = self._args(tmux_action='turn-refresh', session='infra-0',
                          bust_cache=False, if_idle=True)
        with patch.object(hive, '_tmux_turn_refresh', return_value=True) as fn:
            hive.cmd_tmux(args)
        fn.assert_called_once_with(
            'infra-0', bust_cache=False, if_idle=True)

    def test_pairs_action_routes(self):
        args = self._args(tmux_action='pairs', session='infra-0')
        with patch.object(hive, '_tmux_pairs', return_value=True) as fn:
            hive.cmd_tmux(args)
        fn.assert_called_once_with('infra-0')

    def test_pairs_without_session_uses_current_tmux_session(self):
        with patch.object(hive, '_tmux_session',
                          return_value=('$2', 'infra-0')) as found, \
             patch.object(hive, '_build_turn_session', return_value=None) as fn:
            assert hive._tmux_pairs() is False
        found.assert_called_once_with(None)
        fn.assert_called_once_with('$2')

    def test_pairs_of_no_session_fails(self):
        with patch.object(hive, '_tmux_session', return_value=None), \
             patch.object(hive, '_build_turn_session') as build:
            assert hive._tmux_pairs('$9') is False
        build.assert_not_called()

    def test_role_action_routes(self):
        args = self._args(tmux_action='role', role='reviewer')
        with patch.object(hive, '_tmux_role', return_value=True) as fn:
            hive.cmd_tmux(args)
        fn.assert_called_once_with('reviewer')

    def test_status_context_action_routes(self):
        # A config written before #73 passes every value.
        args = self._args(tmux_action='status-context',
                          values=['/x', '80', 'infra-0', '8'])
        with patch.object(hive, '_tmux_status_context') as fn, \
             patch.object(hive, '_tmux_client_activity',
                          return_value=1700000000.0) as activity:
            hive.cmd_tmux(args)
        activity.assert_called_once_with('=infra-0')
        fn.assert_called_once_with(
            '/x', '80', 'infra-0', '8', client_activity=1700000000.0)

    def test_status_context_legacy_dollar_session_name_skips_client_lookup(
            self):
        args = self._args(tmux_action='status-context',
                          values=['/x', '80', '$work', '8'])
        with patch.object(hive, '_tmux_status_context') as fn, \
             patch.object(hive, '_tmux_client_activity') as activity:
            hive.cmd_tmux(args)
        activity.assert_not_called()
        fn.assert_called_once_with(
            '/x', '80', '$work', '8', client_activity=None)

    @pytest.mark.parametrize(('values', 'pane', 'width'), [
        (['$3', '%5', '80'], '%5', '80'),
        (['$3', '%5'], '%5', ''),
        # A config written before the pane's id was passed.
        (['$3', '80'], '$3', '80'),
        (['$3'], '$3', ''),
    ])
    def test_status_context_reads_the_rest_from_tmux(self, values, pane,
                                                      width):
        # status-right passes only the session's and the pane's ids and the
        # client's width, which is empty when no client asks (#73).
        args = self._args(tmux_action='status-context', values=values)
        shown = {'#{session_windows}\t#{session_name}': '8\t$work "x"',
                 '#{pane_current_path}': '/x\ny\tz/{a,b}'}
        read = []

        def value(target, fmt):
            read.append((target, fmt))
            return shown[fmt]

        with patch.object(hive, '_tmux_status_context') as fn, \
             patch.object(hive, '_tmux_value', side_effect=value), \
             patch.object(hive, '_tmux_client_activity',
                          return_value=1700000123.0) as activity:
            hive.cmd_tmux(args)
        assert set(read) == {(pane, '#{pane_current_path}'),
                             ('$3', '#{session_windows}\t#{session_name}')}
        activity.assert_called_once_with('$3')
        fn.assert_called_once_with(
            '/x\ny\tz/{a,b}', width, '$work "x"', '8',
            client_activity=1700000123.0)

    def test_git_sync_action_routes(self):
        args = self._args(tmux_action='git-sync', pane_path='/x')
        with patch.object(hive, '_tmux_git_sync') as fn, \
             patch.object(hive, '_tmux_client_activity',
                          return_value=1700000456.0) as activity:
            hive.cmd_tmux(args)
        activity.assert_called_once_with()
        fn.assert_called_once_with('/x', client_activity=1700000456.0)

    def test_popup_action_routes(self):
        args = self._args(tmux_action='popup', cwd='/x',
                          client='/dev/ttys000', pane='%7',
                          popup_command=['hive', 'status'])
        with patch.object(hive, '_tmux_popup') as fn:
            hive.cmd_tmux(args)
        fn.assert_called_once_with(
            '/x', ['hive', 'status'], client='/dev/ttys000', pane='%7')

    def test_exits_when_tmux_missing(self):
        args = self._args(tmux_action=None, hive=None, list_hives=False)
        with patch.object(hive, '_tmux_available', return_value=False):
            with pytest.raises(SystemExit):
                hive.cmd_tmux(args)

    def test_list_action(self, capsys):
        args = self._args(tmux_action=None, list_hives=True)
        with patch.object(hive, '_tmux_available', return_value=True), \
             patch.object(hive, '_load_apiary', return_value=None):
            hive.cmd_tmux(args)
        assert 'No hives configured' in capsys.readouterr().out

    def test_unresolvable_hive_exits(self):
        args = self._args(tmux_action=None, list_hives=False, hive='nope')
        with patch.object(hive, '_tmux_available', return_value=True), \
             patch.object(hive, '_resolve_tmux_hive', return_value=None):
            with pytest.raises(SystemExit):
                hive.cmd_tmux(args)


class TestTmuxPopup:
    @pytest.mark.parametrize(('line_count', 'paged'), ((1, False), (100, True)))
    def test_targets_originating_client_for_dimensions_and_popup(
            self, tmp_path, line_count, paged):
        tmpfile = tmp_path / 'popup-output'
        fd = os.open(tmpfile, os.O_CREAT | os.O_RDWR)

        def fake_run(args, **kwargs):
            if args == ['hive', 'status']:
                kwargs['stdout'].write('status output\n' * line_count)
                return subprocess.CompletedProcess(args, 0)
            if args[:3] == ['tmux', 'display-message', '-p']:
                value = '120\n' if args[-1] == '#{window_width}' else '40\n'
                return subprocess.CompletedProcess(
                    args, 0, stdout=value, stderr='')
            return subprocess.CompletedProcess(args, 0, stdout='', stderr='')

        with patch('tempfile.mkstemp', return_value=(fd, str(tmpfile))), \
             patch.object(hive.subprocess, 'run', side_effect=fake_run) as run:
            hive._tmux_popup(
                '/workspace', ['hive', 'status'],
                client='/dev/ttys000', pane='%7')

        calls = [entry.args[0] for entry in run.call_args_list]
        dimension_calls = [args for args in calls
                           if args[:3] == ['tmux', 'display-message', '-p']]
        assert len(dimension_calls) == 2
        assert all(args[3:7] == ['-c', '/dev/ttys000', '-t', '%7']
                   for args in dimension_calls)
        popup_calls = [args for args in calls
                       if args[:2] == ['tmux', 'display-popup']]
        assert len(popup_calls) == 1
        assert popup_calls[0][2:6] == [
            '-c', '/dev/ttys000', '-t', '%7']
        assert ('-E' in popup_calls[0]) is paged

    def test_no_command_message_targets_originating_client(self):
        with patch.object(hive.subprocess, 'run') as run:
            hive._tmux_popup(
                None, [], client='/dev/ttys000', pane='%7')
        run.assert_called_once_with(
            ['tmux', 'display-message', '-c', '/dev/ttys000', '-t', '%7',
             'hive tmux popup: no command'], capture_output=True)

    def test_reads_the_pane_directory_when_given_none(self, tmp_path):
        # The bindings pass only the pane's id (#73).
        ran_in = []

        def fake_run(args, **kwargs):
            if args == ['hive', 'status']:
                ran_in.append(kwargs['cwd'])
            return subprocess.CompletedProcess(args, 0, stdout='40\n',
                                               stderr='')

        tmpfile = tmp_path / 'popup-output'
        fd = os.open(tmpfile, os.O_CREAT | os.O_RDWR)
        with patch('tempfile.mkstemp', return_value=(fd, str(tmpfile))), \
             patch.object(hive, '_tmux_value',
                          return_value='/x\ny') as value, \
             patch.object(hive.subprocess, 'run', side_effect=fake_run):
            hive._tmux_popup(None, ['hive', 'status'],
                             client='/dev/ttys000', pane='%7')
        value.assert_called_once_with('%7', hive._TMUX_PANE_PATH)
        assert ran_in == ['/x\ny']

    def test_legacy_no_target_call_omits_empty_target_flags(self):
        with patch.object(hive.subprocess, 'run') as run:
            hive._tmux_popup(None, [])
        run.assert_called_once_with(
            ['tmux', 'display-message', 'hive tmux popup: no command'],
            capture_output=True)


# --- Pane environment seeding ------------------------------------------------


class TestTmuxEnvArgs:
    def test_seeds_all_hive_wide_vars(self, tmp_path):
        hive_root = tmp_path / 'infra'
        hive_root.mkdir()
        color = hive._SHELL_PALETTE[1]
        args = hive._tmux_env_args(hive_root, 'infra', color, '3')
        joined = ' '.join(args)
        assert f'HIVE_ROOT={hive_root.resolve()}' in joined
        assert 'HIVE_NAME=infra' in joined
        assert f'HIVE_COLOR={color["name"]}' in joined
        assert f'HIVE_COLOR_RGB={color["rgb"]}' in joined
        assert f'HIVE_COLOR_256={color["c256"]}' in joined
        # Every value is preceded by a -e flag.
        assert args.count('-e') == len([a for a in args if '=' in a])

    def test_includes_hive_number_when_present(self, tmp_path):
        hive_root = tmp_path / 'infra'
        hive_root.mkdir()
        args = hive._tmux_env_args(hive_root, 'infra', hive._SHELL_PALETTE[0], '7')
        assert 'HIVE_NUMBER=7' in args

    def test_omits_hive_number_when_none(self, tmp_path):
        hive_root = tmp_path / 'infra'
        hive_root.mkdir()
        args = hive._tmux_env_args(hive_root, 'infra', hive._SHELL_PALETTE[0], None)
        assert not any(a.startswith('HIVE_NUMBER=') for a in args)


class TestUsedWorkspaces:
    def test_exact_pane_path_counts_workspace(self, fake_hive):
        workspaces = hive._discover_workspaces(fake_hive)
        with patch.object(hive, '_windows_in_session',
                          return_value=[str(fake_hive / 'widget-1')]):
            used = hive._used_workspaces('infra-0', workspaces)
        assert fake_hive / 'widget-1' in used
        assert fake_hive / 'widget-2' not in used

    def test_pane_in_subdir_still_counts_workspace(self, fake_hive):
        # A pane that has cd'd below the workspace root must still mark the
        # workspace as used (ADR-0063 review finding P2).
        workspaces = hive._discover_workspaces(fake_hive)
        with patch.object(hive, '_windows_in_session',
                          return_value=[str(fake_hive / 'widget-1' / 'scripts')]):
            used = hive._used_workspaces('infra-0', workspaces)
        assert fake_hive / 'widget-1' in used

    def test_pane_outside_any_workspace_ignored(self, fake_hive, tmp_path):
        workspaces = hive._discover_workspaces(fake_hive)
        with patch.object(hive, '_windows_in_session',
                          return_value=[str(tmp_path)]):
            used = hive._used_workspaces('infra-0', workspaces)
        assert used == set()


# --- a fake tmux server for _tmux_start and _tmux_kill -----------------------


class FakeTmux:
    """Just enough of a tmux server for `_tmux_start` and `_tmux_kill`.

    `sessions` maps a session name to (HIVE_ROOT or None, window ids,
    attached). Sessions get ids `$0`, `$1`, ... in order, as tmux gives
    them. Every session target must be an id (`$1`, or `$1:1` for a window
    of it), since hive targets a session by its id alone (#58, #73): a
    name target fails the test. `current` names the session `display-message
    -p` reports. Every call is kept in `calls`, every kill (by name) in
    `kills` and every status-line message in `messages`.
    """

    def __init__(self, sessions, list_error=None):
        self.sessions = {
            name: {'id': f'${n}', 'root': root, 'windows': set(windows),
                   'attached': att}
            for n, (name, (root, windows, att)) in enumerate(sessions.items())}
        self.next_id = len(self.sessions)
        self.current: str | None = None
        self.list_error = list_error
        self.windows_error = None
        self.unreadable: set[str] = set()
        # Raw `show-environment` output for a session, e.g. '-HIVE_ROOT'.
        self.env_lines: dict[str, str] = {}
        # Pane paths `list-windows -t <id>` reports, by session name.
        self.panes: dict[str, list[str]] = {}
        self.fail_kill: set[str] = set()
        self.fail_new_window = False
        self.fail_new_session = False
        self.calls: list[list[str]] = []
        self.kills: list[str] = []
        self.made: list[str] = []
        self.messages: list[str] = []
        self.refreshed: list[str] = []  # see _tmux_start below

    @staticmethod
    def _done(returncode=0, stdout='', stderr=''):
        return MagicMock(returncode=returncode, stdout=stdout, stderr=stderr)

    def _session(self, cmd):
        """The name of the session `cmd` targets, or None if there is none."""
        target = cmd[cmd.index('-t') + 1]
        assert target.startswith('$'), f'session not targeted by id: {cmd}'
        sid = target.partition(':')[0]
        return next((name for name, s in self.sessions.items()
                     if s['id'] == sid), None)

    def rename(self, old, new):
        self.sessions = {new if name == old else name: s
                         for name, s in self.sessions.items()}

    def new_windows(self):
        return [c for c in self.calls if c[1] == 'new-window']

    def run(self, cmd, **kw):
        assert cmd[0] == 'tmux', cmd
        utf8 = cmd[1] == '-u'
        if utf8:
            cmd = ['tmux', *cmd[2:]]
        self.calls.append(cmd)
        verb = cmd[1]
        # Without `-u`, tmux prints a tab as `_` for a client it takes for
        # non-UTF-8, which breaks these tab-separated lists.
        if verb in ('list-sessions', 'list-windows'):
            assert utf8, f'listed without -u: {cmd}'
        if verb == 'list-sessions':
            if self.list_error:
                return self._done(1, stderr=self.list_error)
            fmt = cmd[cmd.index('-F') + 1]
            if fmt == '#{session_id}\t#{session_name}':
                return self._done(stdout=''.join(
                    f'{s["id"]}\t{name}\n'
                    for name, s in self.sessions.items()))
            assert fmt == (
                '#{session_id}\t#{session_attached}\t#{session_name}'), cmd
            return self._done(stdout=''.join(
                f'{s["id"]}\t{1 if s["attached"] else 0}\t{name}\n'
                for name, s in self.sessions.items()))
        if verb == 'show-environment':
            name = self._session(cmd)
            if name is None:
                return self._done(1, stderr='no such session')
            if name in self.unreadable:
                return self._done(1, stderr='server exited unexpectedly')
            if name in self.env_lines:
                return self._done(stdout=self.env_lines[name] + '\n')
            root = self.sessions[name]['root']
            if root is None:
                return self._done(1, stderr='unknown variable: HIVE_ROOT')
            return self._done(stdout=f'HIVE_ROOT={root}\n')
        if verb == 'list-windows':
            if '-a' not in cmd:
                name = self._session(cmd)
                return self._done(stdout=_tmux_listing(
                    cmd, [[pane] for pane in self.panes.get(name, [])]))
            if self.windows_error:
                return self._done(1, stderr=self.windows_error)
            assert cmd[cmd.index('-F') + 1] == (
                '#{session_id}\t#{window_id}'), cmd
            return self._done(stdout=''.join(
                f'{s["id"]}\t{window}\n'
                for s in self.sessions.values()
                for window in sorted(s['windows'])))
        if verb == 'new-window':
            target = cmd[cmd.index('-t') + 1]
            assert target.endswith(':'), f'not a new window: {cmd}'
            name = self._session(cmd)
            if self.fail_new_window:
                return self._done(1, stderr='create window failed')
            self.sessions[name]['windows'].add(f'@{len(self.calls)}')
            return self._done()
        if verb == 'new-session':
            if self.fail_new_session:
                return self._done(1, stderr='create session failed')
            name = cmd[cmd.index('-s') + 1]
            assert name not in self.sessions, f'duplicate session: {cmd}'
            windows = ({f'@{len(self.calls)}'} if '-t' not in cmd else
                       self.sessions[self._session(cmd)]['windows'])
            sid = f'${self.next_id}'
            self.sessions[name] = {'id': sid, 'root': None,
                                   'windows': windows, 'attached': False}
            self.next_id += 1
            self.made.append(name)
            assert cmd[3:6] == ['-P', '-F', '#{session_id}'], cmd
            return self._done(stdout=f'{sid}\n')
        if verb == 'display-message':
            if '-p' in cmd:
                assert cmd[-1] == '#{session_id}\t#{session_name}', cmd
                name = self._session(cmd) if '-t' in cmd else self.current
                if name is None:  # tmux prints empty fields, and succeeds
                    return self._done(stdout='\t\n')
                return self._done(
                    stdout=f'{self.sessions[name]["id"]}\t{name}\n')
            self.messages.append(cmd[-1])
            return self._done()
        if verb in ('source-file', 'select-window'):
            assert self._session(cmd) is not None, cmd
            return self._done()
        if verb == 'kill-session':
            name = self._session(cmd)
            target = cmd[cmd.index('-t') + 1]
            self.kills.append(target if name is None else name)
            if name is None or name in self.fail_kill:
                return self._done(1, stderr=f"can't find session: {target}")
            del self.sessions[name]
            return self._done()
        raise AssertionError(f'unexpected tmux call: {cmd}')


# --- _tmux_start (non-exec paths) --------------------------------------------


def _tmux_start(fake, root, tmp_path, *, current, new_window):
    """Run `_tmux_start` against `fake`, from session `current` (or none).

    The sessions whose labels and turn state it refreshes go to
    `fake.refreshed`.
    """
    fake.current = current
    with patch.dict(hive.os.environ), \
         patch.object(hive.subprocess, 'run', side_effect=fake.run), \
         patch.object(hive, '_TMUX_DIR', tmp_path / 'hive-tmux'), \
         patch.object(hive, '_tmux_refresh_labels',
                      side_effect=lambda s: fake.refreshed.append(s)), \
         patch.object(hive, '_tmux_turn_refresh',
                      side_effect=lambda s, **_: fake.refreshed.append(s)), \
         patch.object(hive.os, 'execlp') as execlp:
        if current is None:
            hive.os.environ.pop('TMUX', None)
        else:
            hive.os.environ['TMUX'] = '/tmp/tmux-test/default,1,0'
        ok = hive._tmux_start(root, hive._SHELL_PALETTE[0],
                              new_window=new_window)
    return ok, execlp


class TestTmuxStartNewWindow:
    def _run_new_window(self, fake_hive, tmp_path, panes, current='infra-0'):
        fake = FakeTmux({current: (str(fake_hive), {'@1'}, True)})
        fake.panes[current] = panes
        ok, execlp = _tmux_start(fake, fake_hive, tmp_path, current=current,
                                 new_window=True)
        assert ok
        execlp.assert_not_called()
        assert fake.made == []
        return fake.new_windows()

    def test_new_window_picks_unused_workspace(self, fake_hive, tmp_path):
        runs = self._run_new_window(fake_hive, tmp_path,
                                    [str(fake_hive / 'widget-1')])
        assert len(runs) == 1
        cmd = runs[0]
        # Opens a window on the first unused workspace (widget-2)...
        assert cmd[:6] == ['tmux', 'new-window', '-t', '$0:',
                           '-c', str(fake_hive / 'widget-2')]
        # ...with the HIVE_* env seeded at creation time.
        assert '-e' in cmd
        assert 'HIVE_NAME=infra' in cmd
        assert 'HIVE_NUMBER=2' in cmd

    def test_new_window_skips_workspace_with_pane_in_subdir(
            self, fake_hive, tmp_path):
        # widget-1 has a pane sitting in a subdirectory — it must still be
        # treated as used, so the new window lands on widget-2, not a
        # duplicate widget-1 (ADR-0063 review finding P2).
        runs = self._run_new_window(
            fake_hive, tmp_path, [str(fake_hive / 'widget-1' / 'scripts')])
        assert len(runs) == 1
        assert runs[0][:6] == ['tmux', 'new-window', '-t', '$0:',
                               '-c', str(fake_hive / 'widget-2')]

    def test_new_window_falls_back_to_hive_root(self, fake_hive, tmp_path):
        # Every workspace already windowed — open in the hive root, no
        # HIVE_NUMBER, no error.
        panes = [str(fake_hive / f'widget-{n}') for n in (1, 2, 3)]
        runs = self._run_new_window(fake_hive, tmp_path, panes)
        assert len(runs) == 1
        assert runs[0][:6] == ['tmux', 'new-window', '-t', '$0:',
                               '-c', str(fake_hive)]
        assert not any(a.startswith('HIVE_NUMBER=') for a in runs[0])

    def test_failed_new_window_is_a_failure(self, fake_hive, tmp_path):
        fake = FakeTmux({'infra-0': (str(fake_hive), {'@1'}, True)})
        fake.fail_new_window = True
        ok, _ = _tmux_start(fake, fake_hive, tmp_path, current='infra-0',
                            new_window=True)
        assert not ok and len(fake.new_windows()) == 1

    def test_already_in_session_without_new_window_is_noop(
            self, fake_hive, tmp_path, capsys):
        fake = FakeTmux({'infra-0': (str(fake_hive), {'@1'}, True)})
        ok, execlp = _tmux_start(fake, fake_hive, tmp_path,
                                 current='infra-0', new_window=False)
        assert ok
        execlp.assert_not_called()
        assert [c[1] for c in fake.calls] == ['display-message',
                                              'show-environment']
        assert 'Already in infra session' in capsys.readouterr().out


class TestTmuxStartRenamedSession:
    """A session is the hive's by its HIVE_ROOT, whatever it is called."""

    @pytest.fixture
    def roots(self, tmp_path):
        roots = {'web': tmp_path / 'web', 'other': tmp_path / 'other'}
        for root in roots.values():
            for n in (1, 2):
                (root / f'{root.name}-{n}' / '.git').mkdir(parents=True)
        return roots

    @pytest.mark.parametrize('renamed', ['client-web', '1', 'web', '$work'])
    def test_new_window_lands_in_a_renamed_session(self, roots, tmp_path,
                                                   renamed):
        # `1` would read as window index 1, `web` could prefix-match a
        # `web-*` session and `$work` reads as a session id, even as
        # `=$work` (#73): the target must be the session's id.
        web = roots['web']
        fake = FakeTmux({renamed: (str(web), {'@1'}, True),
                         'web-3': (str(roots['other']), {'@9'}, False)})
        fake.panes[renamed] = [str(web / 'web-1')]
        ok, execlp = _tmux_start(fake, web, tmp_path, current=renamed,
                                 new_window=True)
        assert ok
        execlp.assert_not_called()
        assert set(fake.sessions) == {renamed, 'web-3'}
        assert [c[:6] for c in fake.new_windows()] == [
            ['tmux', 'new-window', '-t', '$0:',
             '-c', str(web / 'web-2')]]
        assert len(fake.sessions[renamed]['windows']) == 2

    @pytest.mark.parametrize('called', ['scratch', '$scratch'])
    @pytest.mark.parametrize('owner', [None, 'other'])
    def test_new_window_outside_the_hive_makes_nothing(
            self, roots, tmp_path, monkeypatch, capsys, owner, called):
        # The session is the backtick+c caller's, but its HIVE_ROOT is
        # missing or another hive's: say why, open nothing, make nothing.
        # The output names the session, whatever it is called.
        monkeypatch.setenv('TMUX', '/tmp/tmux-test/default,1,0')
        root = None if owner is None else str(roots[owner])
        fake = FakeTmux({called: (root, {'@1'}, True),
                         'web-0': (str(roots['web']), {'@2'}, False)})
        ok, execlp = _tmux_start(fake, roots['web'], tmp_path,
                                 current=called, new_window=True)
        assert not ok
        execlp.assert_not_called()
        assert fake.made == [] and fake.new_windows() == []
        assert set(fake.sessions) == {called, 'web-0'}
        why = (f'session {called} has no HIVE_ROOT' if owner is None else
               f'session {called} belongs to hive {roots["other"]}')
        assert fake.messages == [f'hive web: no new window: {why}.']
        assert why in capsys.readouterr().err

    def test_new_window_with_unreadable_hive_root_makes_nothing(
            self, roots, tmp_path, monkeypatch):
        monkeypatch.setenv('TMUX', '/tmp/tmux-test/default,1,0')
        fake = FakeTmux({'client-web': (str(roots['web']), {'@1'}, True)})
        fake.unreadable.add('client-web')
        ok, _ = _tmux_start(fake, roots['web'], tmp_path,
                            current='client-web', new_window=True)
        assert not ok
        assert fake.made == [] and fake.new_windows() == []
        assert fake.messages == [
            'hive web: no new window: could not read the HIVE_ROOT of '
            'session client-web.']

    def test_new_window_outside_tmux_makes_nothing(self, roots, tmp_path,
                                                   monkeypatch, capsys):
        monkeypatch.delenv('TMUX', raising=False)
        fake = FakeTmux({'web-0': (str(roots['web']), {'@1'}, False)})
        ok, execlp = _tmux_start(fake, roots['web'], tmp_path, current=None,
                                 new_window=True)
        assert not ok
        execlp.assert_not_called()
        assert fake.calls == []
        assert 'not running inside a tmux session' in capsys.readouterr().err

    def test_status_line_message_keeps_a_hash_literal(self, roots, tmp_path,
                                                      monkeypatch):
        monkeypatch.setenv('TMUX', '/tmp/tmux-test/default,1,0')
        fake = FakeTmux({'#{host}': (None, {'@1'}, True)})
        _tmux_start(fake, roots['web'], tmp_path, current='#{host}',
                    new_window=True)
        assert fake.messages == [
            'hive web: no new window: session ##{host} has no HIVE_ROOT.']

    @pytest.mark.parametrize('renamed', ['client-web', '$work'])
    def test_already_in_a_renamed_session(self, roots, tmp_path, capsys,
                                          renamed):
        fake = FakeTmux({renamed: (str(roots['web']), {'@1'}, True)})
        ok, execlp = _tmux_start(fake, roots['web'], tmp_path,
                                 current=renamed, new_window=False)
        assert ok
        execlp.assert_not_called()
        assert fake.made == []
        assert (f'Already in web session: {renamed}'
                in capsys.readouterr().out)

    def test_a_new_session_is_targeted_by_its_id(self, tmp_path):
        # Hive `$web` names its sessions `$web-<N>`, which tmux reads as
        # session ids. Once made, the session is set up, refreshed and
        # attached to by the id tmux gave it.
        root = tmp_path / '$web'
        for n in (1, 2):
            (root / f'$web-{n}' / '.git').mkdir(parents=True)
        fake = FakeTmux({'notes': (None, {'@1'}, False)})
        ok, execlp = _tmux_start(fake, root, tmp_path, current=None,
                                 new_window=False)
        assert fake.made == ['$web-0']
        assert fake.sessions['$web-0']['id'] == '$1'
        assert [c[:4] for c in fake.new_windows()] == [
            ['tmux', 'new-window', '-t', '$1:']]
        assert ['tmux', 'select-window', '-t', '$1:1'] in fake.calls
        assert any(c[:4] == ['tmux', 'source-file', '-t', '$1']
                   for c in fake.calls)
        assert fake.refreshed == ['$1', '$1']
        execlp.assert_called_once_with(
            'tmux', 'tmux', 'attach-session', '-t', '$1')

    def test_a_session_tmux_could_not_make_is_a_failure(self, roots,
                                                        tmp_path, capsys):
        fake = FakeTmux({})
        fake.fail_new_session = True
        ok, execlp = _tmux_start(fake, roots['web'], tmp_path, current=None,
                                 new_window=False)
        assert not ok
        execlp.assert_not_called()
        assert fake.refreshed == [] and fake.new_windows() == []
        assert ('Could not start tmux session web-0'
                in capsys.readouterr().err)

    @pytest.mark.parametrize('renamed', ['client-web', 'client web', '$work'])
    def test_outside_tmux_joins_the_group_of_a_renamed_session(
            self, roots, tmp_path, renamed):
        # The only session of hive web is renamed (a name with a space, and
        # one tmux can only target by id, included), and another hive's
        # session holds the name `web-0`: join web's windows, by the
        # session's id, under a name nothing has.
        fake = FakeTmux({'web-0': (str(roots['other']), {'@9'}, False),
                         renamed: (str(roots['web']), {'@1', '@2'}, True)})
        ok, execlp = _tmux_start(fake, roots['web'], tmp_path, current=None,
                                 new_window=False)
        made = [c for c in fake.calls if c[1] == 'new-session']
        assert made == [['tmux', 'new-session', '-d', '-P', '-F',
                         '#{session_id}', '-t', '$1', '-s', 'web-1']]
        assert fake.sessions['web-1']['windows'] == {'@1', '@2'}
        assert fake.new_windows() == []
        execlp.assert_called_once_with(
            'tmux', 'tmux', 'attach-session', '-t', '$2')

    def test_another_hives_session_is_no_group_to_join(self, roots,
                                                        tmp_path):
        fake = FakeTmux({'web-0': (str(roots['other']), {'@9'}, False),
                         'notes': (None, {'@8'}, False)})
        _tmux_start(fake, roots['web'], tmp_path, current=None,
                    new_window=False)
        made = [c for c in fake.calls if c[1] == 'new-session']
        assert len(made) == 1 and '-t' not in made[0]
        assert made[0][:8] == ['tmux', 'new-session', '-d', '-P', '-F',
                               '#{session_id}', '-s', 'web-1']


class TestTmuxStartKeepsHivesApart:
    """Hive `home` must not join, or add windows to, hive `home-dc`."""

    @pytest.fixture
    def roots(self, tmp_path):
        home = tmp_path / 'home'
        (home / 'home-1' / '.git').mkdir(parents=True)
        dc = tmp_path / 'home-dc'
        dc.mkdir()
        return home, dc

    def test_new_session_does_not_join_home_dc_group(self, roots, tmp_path):
        home, dc = roots
        fake = FakeTmux({'home-dc-0': (str(dc), {'@7'}, True),
                         'home-dc-1': (str(dc), {'@7'}, False)})
        _, execlp = _tmux_start(fake, home, tmp_path, current=None,
                                new_window=False)
        new = [c for c in fake.calls if c[1] == 'new-session']
        assert new and new[0][:8] == ['tmux', 'new-session', '-d', '-P',
                                      '-F', '#{session_id}', '-s', 'home-0']
        assert not any('-t' in c for c in new)
        execlp.assert_called_once_with(
            'tmux', 'tmux', 'attach-session', '-t', '$2')

    def test_joins_its_own_group_even_when_listed_after_home_dc(
            self, roots, tmp_path):
        home, dc = roots
        fake = FakeTmux({'home-dc-0': (str(dc), {'@7'}, False),
                         'home-1': (str(home), {'@1'}, False)})
        _tmux_start(fake, home, tmp_path, current=None, new_window=False)
        new = [c for c in fake.calls if c[1] == 'new-session']
        assert new == [['tmux', 'new-session', '-d', '-P', '-F',
                        '#{session_id}', '-t', '$1', '-s', 'home-2']]

    def test_new_window_from_home_dc_session_does_not_land_there(
            self, roots, tmp_path):
        home, dc = roots
        fake = FakeTmux({'home-dc-0': (str(dc), {'@7'}, True)})
        ok, _ = _tmux_start(fake, home, tmp_path, current='home-dc-0',
                            new_window=True)
        assert not ok
        assert fake.new_windows() == [] and fake.made == []


# --- hive tmux kill ----------------------------------------------------------


class TestTmuxKill:
    @pytest.fixture
    def hives(self, tmp_path):
        roots = {'home': tmp_path / 'home', 'home-dc': tmp_path / 'home-dc',
                 'other-home': tmp_path / 'elsewhere' / 'home'}
        for root in roots.values():
            root.mkdir(parents=True)
        return roots

    def _kill(self, fake, root, *, yes=True, current=None, tty=False,
              answer=None):
        """Run `_tmux_kill` against `fake`, from session `current` (or none).

        `answer` is the reply to the question, or a function giving it.
        """
        fake.current = current
        prompt = answer if callable(answer) else lambda _: answer
        with patch.dict(hive.os.environ), \
             patch.object(hive.subprocess, 'run', side_effect=fake.run), \
             patch.object(hive.sys.stdin, 'isatty', return_value=tty), \
             patch('builtins.input', side_effect=prompt) as asked:
            if current is None:
                hive.os.environ.pop('TMUX', None)
            else:
                hive.os.environ['TMUX'] = '/tmp/tmux-test/default,1,0'
            ok = hive._tmux_kill(root, assume_yes=yes)
        return ok, asked

    def test_kills_the_hives_sessions_by_hive_root_not_name(self, hives,
                                                            capsys):
        # A session renamed with prefix + `$` keeps its HIVE_ROOT, so it is
        # still the hive's; a name that looks like the hive's proves nothing.
        home, dc = str(hives['home']), str(hives['home-dc'])
        other = str(hives['other-home'])
        fake = FakeTmux({
            'home-0': (home, {'@1'}, True),
            'client-home': (home, {'@1'}, False),
            '1': (home, {'@1'}, False),
            'home-01': (home, {'@1'}, False),
            'home-dc-0': (dc, {'@7'}, True),
            'home-dc-1': (dc, {'@7'}, False),
            'home-3': (other, {'@4'}, False),
            'renamed-elsewhere': (other, {'@4'}, False),
            'notes': (None, {'@5'}, False),
        })
        ok, _ = self._kill(fake, hives['home'])
        assert ok
        assert sorted(fake.kills) == ['1', 'client-home', 'home-0', 'home-01']
        assert set(fake.sessions) == {'home-dc-0', 'home-dc-1', 'home-3',
                                      'renamed-elsewhere', 'notes'}
        out = capsys.readouterr().out
        # Only the session named like the hive's is explained.
        assert f'Leaving home-3 alone: its HIVE_ROOT is {other}' in out
        assert 'renamed-elsewhere' not in out and 'notes' not in out
        assert 'home-dc' not in out

    def test_sessions_named_like_ids_are_checked_and_killed_by_id(
            self, hives, capsys):
        # tmux reads a target starting with `$` as a session id, even an
        # exact `=` one: `=$work` names no session at all, and `=$0` names
        # `notes`, whose id is $0. So every session is checked and killed
        # by its id (#58), and an unrelated `$work` is no failure.
        home, other = str(hives['home']), str(hives['other-home'])
        fake = FakeTmux({
            'notes': (None, {'@1'}, False),       # $0
            '$0': (home, {'@2'}, False),          # $1
            '$work': (other, {'@3'}, False),      # $2
            'home-0': (home, {'@4'}, True),       # $3
            '$3': (None, {'@5'}, False),          # $4: home-0's id as a name
            '$hive': (home, {'@6'}, False),       # $5
        })
        ok, _ = self._kill(fake, hives['home'])
        assert ok
        assert sorted(fake.kills) == ['$0', '$hive', 'home-0']
        assert set(fake.sessions) == {'notes', '$work', '$3'}
        captured = capsys.readouterr()
        assert captured.err == ''
        assert 'Hive home: 3 sessions, closing 3 windows' in captured.out
        assert '  home-0  (attached)' in captured.out

    def test_session_renamed_at_the_question_is_still_killed(self, hives):
        # The kill targets the id listed before the question; a session
        # keeps its id through a rename.
        fake = FakeTmux({'home-0': (str(hives['home']), {'@1'}, False),
                         'notes': (None, {'@2'}, False)})

        def rename_then_confirm(_):
            fake.rename('home-0', '$work')
            return 'y'

        ok, _ = self._kill(fake, hives['home'], yes=False, tty=True,
                           answer=rename_then_confirm)
        assert ok and fake.kills == ['$work']
        assert set(fake.sessions) == {'notes'}

    @pytest.mark.parametrize('inside', [False, True])
    def test_server_restarted_at_the_question_kills_nothing_else(
            self, hives, capsys, inside):
        # tmux numbers session ids from $0 on each new server. Here the
        # server exits while the question is open and a new one starts
        # another hive's sessions, which get the ids listed before it. Run
        # from inside, this command's own session is one of them too.
        home, other = str(hives['home']), str(hives['other-home'])
        fake = FakeTmux({'home-0': (home, {'@1'}, False),
                         'home-1': (home, {'@1'}, inside)})

        def restart_then_confirm(_):
            fake.sessions = FakeTmux({
                'other-0': (other, {'@1'}, False),
                'other-1': (other, {'@1'}, inside)}).sessions
            fake.current = 'other-1' if inside else None
            return 'y'

        ok, _ = self._kill(fake, hives['home'], yes=False, tty=True,
                           current='home-1' if inside else None,
                           answer=restart_then_confirm)
        assert not ok
        assert fake.kills == []
        assert set(fake.sessions) == {'other-0', 'other-1'}
        captured = capsys.readouterr()
        assert ('Not killing $0 (was home-0): it is no longer a session of '
                'hive home.') in captured.err
        assert 'Not killing $1 (was home-1)' in captured.err
        assert 'Killed every session' not in captured.out

    def test_killing_home_dc_leaves_home_running(self, hives):
        home, dc = str(hives['home']), str(hives['home-dc'])
        fake = FakeTmux({
            'home-0': (home, {'@1'}, True),
            'home-dc-0': (dc, {'@7'}, True),
            'home-dc-1': (dc, {'@7'}, False),
        })
        ok, _ = self._kill(fake, hives['home-dc'])
        assert ok
        assert sorted(fake.kills) == ['home-dc-0', 'home-dc-1']
        assert set(fake.sessions) == {'home-0'}

    def test_same_named_hive_elsewhere_is_left_alone(self, hives, capsys):
        fake = FakeTmux({
            'home-0': (str(hives['home']), {'@1'}, False),
            'home-1': (str(hives['other-home']), {'@4'}, False),
        })
        ok, _ = self._kill(fake, hives['home'])
        assert ok
        assert fake.kills == ['home-0']
        out = capsys.readouterr().out
        assert 'Leaving home-1 alone' in out
        assert str(hives['other-home']) in out

    @pytest.mark.parametrize('env_line', [
        None,             # never set: tmux says "unknown variable"
        '-HIVE_ROOT',     # marked removed
        'HIVE_ROOT=',     # empty: once read as the current directory
        'HIVE_ROOT=home', # relative
    ])
    @pytest.mark.parametrize('cwd', ['root', 'parent'])
    def test_session_without_usable_hive_root_is_left_alone(
            self, hives, monkeypatch, capsys, env_line, cwd):
        # hive sets HIVE_ROOT on every session it makes, so a `<hive>-<N>`
        # session without one was made some other way. Run from the hive
        # root (where an empty value would resolve to the hive) and from
        # its parent (where the relative `home` would).
        home = str(hives['home'])
        fake = FakeTmux({'home-0': (home, {'@1'}, False),
                         'home-7': (None, {'@7'}, False)})
        if env_line is not None:
            fake.env_lines['home-7'] = env_line
        monkeypatch.chdir(hives['home'] if cwd == 'root'
                          else hives['home'].parent)
        ok, _ = self._kill(fake, hives['home'])
        assert ok
        assert fake.kills == ['home-0']
        assert 'Leaving home-7 alone: it has no HIVE_ROOT' in (
            capsys.readouterr().out)

    def test_only_unusable_hive_roots_kills_nothing(self, hives, capsys):
        fake = FakeTmux({'home-0': (None, {'@1'}, False)})
        ok, _ = self._kill(fake, hives['home'])
        assert ok and fake.kills == []
        assert 'No tmux sessions for hive home' in capsys.readouterr().out

    @pytest.mark.parametrize('renamed', ['client-home', '$work'])
    def test_renamed_session_is_killed_last_when_current(self, hives, capsys,
                                                         renamed):
        home = str(hives['home'])
        fake = FakeTmux({renamed: (home, {'@1'}, True),
                         'home-1': (home, {'@1'}, False)})
        ok, _ = self._kill(fake, hives['home'], current=renamed)
        assert ok and fake.kills == ['home-1', renamed]
        assert f'Killing {renamed} last' in capsys.readouterr().out

    def test_unreadable_session_of_any_name_fails_the_kill(self, hives,
                                                           capsys):
        # Any session could be a renamed one of this hive's.
        home = str(hives['home'])
        fake = FakeTmux({'home-0': (home, {'@1'}, False),
                         'client-x': (home, {'@2'}, False)})
        fake.unreadable.add('client-x')
        ok, _ = self._kill(fake, hives['home'])
        assert not ok and fake.kills == ['home-0']
        assert 'Leaving client-x alone: could not read its HIVE_ROOT' in (
            capsys.readouterr().err)

    def test_every_candidate_unreadable_is_an_error(self, hives, capsys):
        home = str(hives['home'])
        fake = FakeTmux({'home-0': (home, {'@1'}, False),
                         'home-1': (home, {'@1'}, False)})
        fake.unreadable.update({'home-0', 'home-1'})
        ok, _ = self._kill(fake, hives['home'])
        assert not ok and fake.kills == []
        captured = capsys.readouterr()
        # A failed check must not read as "nothing to kill".
        assert 'No tmux sessions' not in captured.out
        assert 'Nothing killed: could not check 2 possible sessions' in (
            captured.err)

    def test_failed_window_listing_kills_nothing(self, hives, capsys):
        fake = FakeTmux({'home-0': (str(hives['home']), {'@1'}, False)})
        fake.windows_error = 'server exited unexpectedly'
        ok, _ = self._kill(fake, hives['home'])
        assert not ok and fake.kills == []
        assert 'Could not list tmux windows' in capsys.readouterr().err

    def test_failed_kill_of_current_session_is_reported(self, hives, capsys):
        home = str(hives['home'])
        fake = FakeTmux({'home-0': (home, {'@1'}, False),
                         'home-1': (home, {'@1'}, True)})
        fake.fail_kill.add('home-1')
        ok, _ = self._kill(fake, hives['home'], current='home-1')
        assert not ok
        assert fake.kills == ['home-0', 'home-1']
        assert 'Could not kill home-1' in capsys.readouterr().err

    @pytest.mark.parametrize('leaf', ['a.b', 'a:b'])
    def test_name_tmux_rewrites_is_found_by_hive_root(self, tmp_path, leaf):
        # tmux runs hive `a.b`'s sessions as `a_b-N`; HIVE_ROOT still
        # names the hive.
        root = tmp_path / leaf
        root.mkdir()
        fake = FakeTmux({'a_b-0': (str(root), {'@1'}, False)})
        ok, _ = self._kill(fake, root)
        assert ok and fake.kills == ['a_b-0']

    def test_unreadable_hive_root_is_left_alone_and_fails(self, hives, capsys):
        home = str(hives['home'])
        fake = FakeTmux({'home-0': (home, {'@1'}, False),
                         'home-1': (home, {'@1'}, False)})
        fake.unreadable.add('home-1')
        ok, _ = self._kill(fake, hives['home'])
        assert not ok
        assert fake.kills == ['home-0']
        assert 'could not read its HIVE_ROOT' in capsys.readouterr().err

    def test_current_session_is_killed_last(self, hives):
        home = str(hives['home'])
        fake = FakeTmux({name: (home, {'@1', '@2'}, name == 'home-1')
                         for name in ('home-0', 'home-1', 'home-2')})
        ok, _ = self._kill(fake, hives['home'], current='home-1')
        assert ok
        assert sorted(fake.kills) == ['home-0', 'home-1', 'home-2']
        assert fake.kills[-1] == 'home-1'

    def test_no_sessions_for_hive_kills_nothing(self, hives, capsys):
        fake = FakeTmux({'home-dc-0': (str(hives['home-dc']), {'@7'}, True)})
        ok, _ = self._kill(fake, hives['home'])
        assert ok and fake.kills == []
        assert 'No tmux sessions for hive home' in capsys.readouterr().out

    @pytest.mark.parametrize('stderr', [
        'no server running on /tmp/tmux-501/default',
        'error connecting to /tmp/tmux-501/default (No such file or directory)',
    ])
    def test_no_server_kills_nothing(self, hives, stderr):
        fake = FakeTmux({}, list_error=stderr)
        ok, _ = self._kill(fake, hives['home'])
        assert ok and fake.kills == []

    def test_failed_listing_is_an_error_not_an_empty_hive(self, hives, capsys):
        fake = FakeTmux({}, list_error='error connecting to x (Permission denied)')
        ok, _ = self._kill(fake, hives['home'])
        assert not ok and fake.kills == []
        assert 'Could not list tmux sessions' in capsys.readouterr().err

    def test_without_yes_or_terminal_refuses(self, hives, capsys):
        fake = FakeTmux({'home-0': (str(hives['home']), {'@1'}, False)})
        ok, asked = self._kill(fake, hives['home'], yes=False, tty=False)
        assert not ok and fake.kills == []
        asked.assert_not_called()
        assert '--yes' in capsys.readouterr().err

    @pytest.mark.parametrize('answer', ['', 'n', 'no', 'nope'])
    def test_declining_kills_nothing(self, hives, answer):
        fake = FakeTmux({'home-0': (str(hives['home']), {'@1'}, False)})
        ok, asked = self._kill(fake, hives['home'], yes=False, tty=True,
                               answer=answer)
        assert ok and fake.kills == []
        asked.assert_called_once()

    @pytest.mark.parametrize('answer', ['y', 'Y', 'yes', ' yes '])
    def test_confirming_kills(self, hives, answer):
        fake = FakeTmux({'home-0': (str(hives['home']), {'@1'}, False)})
        ok, _ = self._kill(fake, hives['home'], yes=False, tty=True,
                           answer=answer)
        assert ok and fake.kills == ['home-0']

    def test_failed_kill_is_reported(self, hives, capsys):
        home = str(hives['home'])
        fake = FakeTmux({'home-0': (home, {'@1'}, False),
                         'home-1': (home, {'@1'}, False)})
        fake.fail_kill.add('home-0')
        ok, _ = self._kill(fake, hives['home'])
        assert not ok
        assert sorted(fake.kills) == ['home-0', 'home-1']
        assert 'Could not kill home-0' in capsys.readouterr().err

    def test_shared_windows_are_counted_once(self, hives, capsys):
        home = str(hives['home'])
        windows = {'@1', '@2', '@3'}
        fake = FakeTmux({'home-0': (home, windows, True),
                         'home-1': (home, windows, False)})
        self._kill(fake, hives['home'])
        out = capsys.readouterr().out
        assert 'Hive home: 2 sessions, closing 3 windows' in out
        assert 'home-0  (attached)' in out

    def test_reports_windows_another_session_keeps_open(self, hives, capsys):
        home = str(hives['home'])
        fake = FakeTmux({'home-0': (home, {'@1', '@2'}, True),
                         'scratch': (None, {'@2'}, False)})
        ok, _ = self._kill(fake, hives['home'])
        assert ok and fake.kills == ['home-0']
        out = capsys.readouterr().out
        assert 'closing 1 window.' in out
        assert ('1 window stays open: also in scratch, which is not part '
                'of hive home.') in out

    def test_windows_kept_by_several_sessions_read_plural(self, hives,
                                                          capsys):
        home = str(hives['home'])
        fake = FakeTmux({'home-0': (home, {'@1', '@2', '@3'}, True),
                         'notes': (None, {'@2'}, False),
                         'scratch': (None, {'@3'}, False)})
        self._kill(fake, hives['home'])
        assert ('2 windows stay open: also in notes, scratch, which are not '
                'part of hive home.') in capsys.readouterr().out


class TestTmuxKillCli:
    """`hive tmux kill` through the real parser and main()."""

    def _main(self, monkeypatch, argv, kill_ok=True):
        monkeypatch.setattr(sys, 'argv', argv)
        root = Path('/hives/home')
        with patch.object(hive, '_tmux_available', return_value=True), \
             patch.object(hive, '_resolve_tmux_hive',
                          return_value=root) as resolve, \
             patch.object(hive, '_tmux_kill',
                          return_value=kill_ok) as kill, \
             patch.object(hive, '_tmux_start') as start:
            hive.main()
        start.assert_not_called()
        return resolve, kill, root

    def test_positional_hive_and_yes(self, monkeypatch):
        resolve, kill, root = self._main(
            monkeypatch, ['hive', 'tmux', 'kill', 'home', '--yes'])
        resolve.assert_called_once_with('home')
        kill.assert_called_once_with(root, assume_yes=True)

    def test_tmux_level_hive_flag(self, monkeypatch):
        resolve, kill, root = self._main(
            monkeypatch, ['hive', 'tmux', '--hive', 'home', 'kill'])
        resolve.assert_called_once_with('home')
        kill.assert_called_once_with(root, assume_yes=False)

    def test_defaults_to_cwd_hive(self, monkeypatch):
        resolve, kill, root = self._main(monkeypatch,
                                         ['hive', 'tmux', 'kill', '-y'])
        resolve.assert_called_once_with(None)
        kill.assert_called_once_with(root, assume_yes=True)

    def test_naming_the_hive_twice_is_refused(self, monkeypatch, capsys):
        with pytest.raises(SystemExit) as exc:
            self._main(monkeypatch,
                       ['hive', 'tmux', '--hive', 'home', 'kill', 'home-dc'])
        assert exc.value.code == 2
        assert 'Name the hive once' in capsys.readouterr().err

    def test_failed_kill_exits_nonzero(self, monkeypatch):
        with pytest.raises(SystemExit) as exc:
            self._main(monkeypatch, ['hive', 'tmux', 'kill', 'home', '-y'],
                       kill_ok=False)
        assert exc.value.code == 1

    def test_subcommand_name_survives_parsing(self, monkeypatch):
        monkeypatch.setattr(sys, 'argv', ['hive', 'tmux', 'kill', 'home'])
        with patch.object(hive, 'cmd_tmux') as fn:
            hive.main()
        args = fn.call_args[0][0]
        assert args.command == 'tmux'
        assert args.tmux_action == 'kill'
        assert args.kill_hive == 'home'


class TestTmuxStartCli:
    @pytest.mark.parametrize('started', [True, False])
    def test_refused_new_window_exits_nonzero(self, monkeypatch, started):
        monkeypatch.setattr(sys, 'argv', ['hive', 'tmux', '--hive', 'home',
                                          '--new-window'])
        with patch.object(hive, '_tmux_available', return_value=True), \
             patch.object(hive, '_resolve_tmux_hive',
                          return_value=Path('/hives/home')), \
             patch.object(hive, '_hive_color'), \
             patch.object(hive, '_appearance_mode'), \
             patch.object(hive, '_palette_for_mode', return_value={}), \
             patch.object(hive, '_tmux_start', return_value=started) as start:
            if started:
                hive.main()
            else:
                with pytest.raises(SystemExit) as exc:
                    hive.main()
                assert exc.value.code == 1
        assert start.call_args.kwargs == {'new_window': True}


# --- tmux-backed probes ------------------------------------------------------

# The ceiling on a probe's wait for tmux's background work: a hook or
# `run-shell` starting `hive` cold, or a new pane's process starting. A wait
# returns as soon as its condition holds, so a passing run stays fast; this
# only bounds how long a failing one takes. It also bounds each tmux command.
_PROBE_DEADLINE = 10.0


def _wait_until(observe, ready, deadline=_PROBE_DEADLINE):
    """Call `observe()` until `ready()` accepts what it saw; return that.

    Gives up after `deadline` seconds and returns the last observation, so
    the caller's own assertion fails showing what tmux reported.
    """
    give_up = time.monotonic() + deadline
    while True:
        seen = observe()
        if ready(seen) or time.monotonic() >= give_up:
            return seen
        time.sleep(0.02)


@pytest.fixture
def tmux_probe():
    """Run tmux commands against a private server that this test owns.

    The server's socket is in a fresh directory under /tmp, because pytest's
    tmp_path can pass the 104-byte socket path limit on macOS. `-f
    /dev/null` keeps the developer's own tmux config out of the server.
    Teardown kills the server and removes the directory, pass or fail.
    `tmux.socket` is the server's socket.
    """
    socket_dir = Path(tempfile.mkdtemp(prefix='hive-probe-', dir='/tmp'))
    socket = socket_dir / 'sock'

    def tmux(*argv, check=True, env=None):
        return subprocess.run(
            ['tmux', '-S', str(socket), '-f', os.devnull, *argv],
            check=check, capture_output=True, text=True, env=env,
            timeout=_PROBE_DEADLINE)

    tmux.socket = socket
    try:
        yield tmux
    finally:
        try:
            subprocess.run(['tmux', '-S', str(socket), 'kill-server'],
                           capture_output=True, timeout=_PROBE_DEADLINE)
        finally:
            shutil.rmtree(socket_dir, ignore_errors=True)


@pytest.mark.skipif(shutil.which('tmux') is None, reason='tmux not installed')
class TestRenamedSessionTmuxProbe:
    @pytest.mark.parametrize('renamed', ['1', '$work'])
    def test_backtick_c_opens_a_window_in_a_renamed_session(
            self, fake_hive, tmp_path, tmux_probe, renamed):
        # The real backtick+c command, run by a real tmux in a hive session
        # renamed to `1` (which a bare `-t 1` would read as window index 1)
        # or `$work` (which tmux reads as a session id, even as `=$work`).
        probe_home = tmp_path / 'home'
        (probe_home / '.tmux').mkdir(parents=True)
        (probe_home / '.tmux' / 'tmux.conf').touch()
        probe_bin = tmp_path / 'bin'
        probe_bin.mkdir()
        (probe_bin / 'hive').symlink_to(_SCRIPTS_DIR / 'hive.py')
        probe_env = {
            **os.environ,
            'HOME': str(probe_home),
            'PATH': f'{probe_bin}{os.pathsep}{os.environ["PATH"]}',
        }
        probe_env.pop('TMUX', None)
        with patch.object(hive, '_TMUX_DIR', tmp_path / 'hive-tmux'):
            config = hive._write_tmux_config(
                fake_hive, hive._SHELL_PALETTE[0])
        bind_c = next(line for line in config.read_text().splitlines()
                      if line.startswith('bind c run-shell '))
        backtick_c = bind_c[bind_c.index("'") + 1:bind_c.rindex("'")]

        def tmux(*argv, check=True):
            return tmux_probe(*argv, check=check, env=probe_env)

        def pane_paths():
            panes = tmux('list-windows', '-t', sid,
                         '-F', '#{pane_current_path}').stdout.split('\n')
            return [Path(p).resolve() for p in panes if p]

        widgets = [(fake_hive / f'widget-{n}').resolve() for n in (1, 2)]
        sid = tmux('new-session', '-d', '-P', '-F', '#{session_id}',
                   '-s', 'infra-0',
                   '-c', str(fake_hive / 'widget-1')).stdout.strip()
        tmux('source-file', '-t', sid, str(config))
        tmux('rename-session', '-t', sid, renamed)
        # backtick+c picks the first workspace no window's pane is in. Before
        # tmux 3.7 a new pane can report no directory, or the tmux server's,
        # until its process is in widget-1, so wait for that first.
        first = _wait_until(pane_paths, lambda seen: seen == widgets[:1])
        assert first == widgets[:1], 'the first window never reached widget-1'
        ran = tmux('run-shell', '-t', f'{sid}:', backtick_c, check=False)
        assert ran.returncode == 0, (ran.stdout, ran.stderr)
        sessions = tmux('list-sessions', '-F', '#{session_name}')
        assert sessions.stdout.splitlines() == [renamed]
        # The window backtick+c opened can lag the same way.
        panes = _wait_until(pane_paths, lambda seen: seen == widgets)
        assert panes == widgets


@pytest.mark.skipif(shutil.which('tmux') is None, reason='tmux not installed')
class TestTmuxKillProbe:
    def test_kills_exactly_the_hives_sessions_whatever_they_are_called(
            self, tmp_path, monkeypatch, capsys, tmux_probe):
        # A real tmux reads `=$0` as the session with id $0 and cannot
        # target `$work` by name (#58). Among names like that, names that
        # are prefixes of each other and names that are other sessions'
        # ids, `hive tmux kill` kills the hive's sessions and no other.
        home, home_dc = tmp_path / 'home', tmp_path / 'home-dc'
        home.mkdir()
        home_dc.mkdir()
        sessions = [  # name, HIVE_ROOT; tmux gives them ids $0, $1, ...
            ('notes', None),       # $0
            ('$0', home),          # $1: named like notes's id
            ('$work', home_dc),    # $2
            ('home-0', home),      # $3
            ('$3', None),          # $4: named like home-0's id
            ('home', None),        # $5: a prefix of home-0
            ('home-01', home_dc),  # $6: home-0 is a prefix of it
            ('$hive', home),       # $7
            ('home-1', home_dc),   # $8: named like the hive's
        ]
        for name, root in sessions:
            env = [] if root is None else ['-e', f'HIVE_ROOT={root}']
            tmux_probe('new-session', '-d', '-s', name, *env, 'sleep 300')

        def listed():
            out = tmux_probe('-u', 'list-sessions', '-F',
                             '#{session_id}\t#{session_name}').stdout
            return sorted(tuple(line.split('\t')) for line in out.splitlines())

        ids = {name: f'${n}' for n, (name, _) in enumerate(sessions)}
        assert listed() == sorted((ids[n], n) for n, _ in sessions)

        # hive runs plain `tmux`, which TMUX points at the probe server.
        monkeypatch.setenv('TMUX', f'{tmux_probe.socket},0,0')
        monkeypatch.delenv('TMUX_PANE', raising=False)
        assert hive._tmux_kill(home, assume_yes=True)

        assert listed() == sorted((ids[n], n) for n, root in sessions
                                  if root != home)
        captured = capsys.readouterr()
        assert captured.err == ''
        assert 'Hive home: 3 sessions' in captured.out
        assert (f'Leaving home-1 alone: its HIVE_ROOT is {home_dc.resolve()}'
                in captured.out)


@pytest.mark.skipif(shutil.which('tmux') is None, reason='tmux not installed')
class TestPanePathTmuxProbe:
    """tmux's pane path formats, as hive reads them (_TMUX_PANE_PATH)."""

    @staticmethod
    def _dead_pane_in_widget_1(fake_hive, tmux_probe):
        """Open session `probe` on one pane, in widget-1, that has exited.

        tmux reports no current path for a dead pane, as tmux before 3.7
        can for a new one whose process has not started. Returns the TMUX
        value that points hive at the probe server.
        """
        tmux_probe('set-option', '-g', 'remain-on-exit', 'on', ';',
                   'new-session', '-d', '-s', 'probe',
                   '-c', str(fake_hive / 'widget-1'), 'exit 0')
        dead = _wait_until(
            lambda: tmux_probe('display-message', '-p', '-t', '=probe:',
                               '#{pane_dead}').stdout.strip(),
            lambda seen: seen == '1')
        assert dead == '1', 'the pane never exited'
        socket_path = tmux_probe('display-message', '-p', '-t', '=probe:',
                                 '#{socket_path}').stdout.strip()
        return f'{socket_path},0,0'

    def test_picker_counts_a_dead_pane_where_it_was_opened(
            self, fake_hive, tmux_probe):
        tmux_env = self._dead_pane_in_widget_1(fake_hive, tmux_probe)

        with patch.dict(os.environ, {'TMUX': tmux_env}):
            used = hive._used_workspaces(
                'probe', hive._discover_workspaces(fake_hive))

        assert used == {fake_hive / 'widget-1'}

    def test_refresh_labels_a_dead_pane_from_where_it_was_opened(
            self, fake_hive, tmux_probe):
        tmux_env = self._dead_pane_in_widget_1(fake_hive, tmux_probe)

        with patch.dict(os.environ, {'TMUX': tmux_env}):
            assert hive._tmux_refresh_labels('probe')

        name = tmux_probe('display-message', '-p', '-t', '=probe:',
                          '#{window_name}').stdout.strip()
        assert name == 'widget-1'

    def test_new_window_path_is_where_the_window_was_opened(
            self, fake_hive, tmux_probe):
        # The after-new-window hook runs as the pane's process starts, when
        # tmux before 3.7 may not yet see it in its directory. The hook's
        # path names the directory the window was opened in, wherever its
        # process is by then; here the process has already moved on.
        notes = (fake_hive / 'notes').resolve()
        window_id = tmux_probe(
            'new-session', '-d', '-P', '-F', '#{window_id}', '-s', 'probe',
            '-c', str(fake_hive / 'widget-1'),
            f'cd {shlex.quote(str(notes))} && exec sleep 60',
        ).stdout.strip()
        moved = _wait_until(
            lambda: tmux_probe('display-message', '-p', '-t', window_id,
                               '#{pane_current_path}').stdout.strip(),
            lambda seen: bool(seen) and Path(seen).resolve() == notes)
        assert Path(moved).resolve() == notes, 'the pane never left widget-1'

        hook_path = tmux_probe('display-message', '-p', '-t', window_id,
                               hive._TMUX_NEW_PANE_PATH).stdout.strip()

        assert Path(hook_path).resolve() == (fake_hive / 'widget-1').resolve()


@pytest.mark.skipif(shutil.which('tmux') is None, reason='tmux not installed')
class TestStatusBarTmuxProbe:
    def test_generated_config_parses(self, fake_hive, tmp_path, tmux_probe):
        probe_home = tmp_path / 'home'
        probe_tmux_dir = probe_home / '.tmux'
        probe_tmux_dir.mkdir(parents=True)
        # The base config has its own version-aware tests. Keep this probe
        # focused on parsing the generated layer even when CI's tmux is older
        # than the machine targeted by tmux/tmux.conf.
        (probe_tmux_dir / 'tmux.conf').touch()
        probe_env = {**os.environ, 'HOME': str(probe_home)}
        with patch.object(hive, '_TMUX_DIR', tmp_path / 'hive-tmux'):
            config = hive._write_tmux_config(
                fake_hive, hive._SHELL_PALETTE[0])
        tmux_probe('new-session', '-d', '-s', 'probe', env=probe_env)
        sourced = tmux_probe('source-file', '-t', 'probe', str(config),
                             check=False, env=probe_env)
        assert sourced.returncode == 0, sourced.stderr
        hook = tmux_probe('show-hooks', '-t', 'probe', 'after-select-window',
                          env=probe_env)
        assert 'turn-refresh #{q:session_id} --if-idle' in hook.stdout

    def test_new_window_hook_applies_compact_format(
            self, fake_hive, tmp_path, tmux_probe):
        probe_home = tmp_path / 'home'
        probe_tmux_dir = probe_home / '.tmux'
        probe_tmux_dir.mkdir(parents=True)
        (probe_tmux_dir / 'tmux.conf').touch()
        probe_bin = tmp_path / 'bin'
        probe_bin.mkdir()
        (probe_bin / 'hive').symlink_to(_SCRIPTS_DIR / 'hive.py')
        probe_env = {
            **os.environ,
            'HOME': str(probe_home),
            'PATH': f'{probe_bin}{os.pathsep}{os.environ["PATH"]}',
        }
        with patch.object(hive, '_TMUX_DIR', tmp_path / 'hive-tmux'):
            config = hive._write_tmux_config(
                fake_hive, hive._SHELL_PALETTE[0])
        tmux_probe('new-session', '-d', '-s', 'probe', env=probe_env)
        tmux_probe('source-file', '-t', 'probe', str(config), env=probe_env)
        window_id = tmux_probe(
            'new-window', '-P', '-F', '#{window_id}', '-t', 'probe',
            '-c', str(fake_hive / 'widget-1'), env=probe_env).stdout.strip()

        # The after-new-window hook sets the format from `run-shell -b`,
        # which starts `hive` cold: wait for it, not for a fixed time.
        observed = _wait_until(
            lambda: tmux_probe('show-window-options', '-t', window_id,
                               '-v', 'window-status-format',
                               check=False, env=probe_env),
            lambda seen: (seen.returncode == 0 and seen.stdout.rstrip('\n')
                          == hive._WINDOW_STATUS_FORMAT))
        assert observed.returncode == 0, observed.stderr
        assert observed.stdout.rstrip('\n') == hive._WINDOW_STATUS_FORMAT

    def test_compact_formats_are_set_on_every_window(self, tmux_probe):
        tmux_probe('new-session', '-d', '-s', 'probe', '-n', 'one')
        tmux_probe('new-window', '-d', '-t', 'probe', '-n', 'two')
        windows = tmux_probe('list-windows', '-t', 'probe',
                             '-F', '#{window_id}').stdout.splitlines()
        socket_path = tmux_probe('display-message', '-p', '-t', 'probe',
                                 '#{socket_path}').stdout.strip()

        with patch.dict(os.environ, {'TMUX': f'{socket_path},0,0'}):
            hive._set_tmux_window_status(windows[0], '')
            hive._set_tmux_window_status(windows[1], '●')

        for window_id, suffix in zip(windows, ('', '●')):
            inactive = tmux_probe(
                'show-window-options', '-t', window_id,
                '-v', 'window-status-format').stdout.rstrip('\n')
            current = tmux_probe(
                'show-window-options', '-t', window_id,
                '-v', 'window-status-current-format').stdout.rstrip('\n')
            stored_suffix = tmux_probe(
                'show-window-options', '-t', window_id,
                '-v', '@hive_run_suffix').stdout.rstrip('\n')
            assert inactive == hive._WINDOW_STATUS_FORMAT
            assert current == hive._WINDOW_STATUS_CURRENT_FORMAT
            assert stored_suffix == suffix


@pytest.mark.skipif(shutil.which('tmux') is None, reason='tmux not installed')
class TestIdsOnlyTmuxProbe:
    def test_hooks_and_bindings_hand_hive_only_ids(
            self, fake_hive, tmp_path, monkeypatch, tmux_probe):
        # A real tmux runs the generated hooks and bindings through the
        # shell, from panes in a directory and a session whose names hold
        # what the shell would split or run, even escaped with `q:` before
        # tmux 3.8 (#73): a newline, a tab, `{a,b}`, `$(…)`, backquotes,
        # quotes and `;`. A stand-in `hive` records its arguments: only ids
        # and numbers reach it. hive reads the directory and the name from
        # tmux, intact, and nothing in either name runs.
        ran = tmp_path / 'ran'
        run = '$(touch $PROBE_RAN) `touch $PROBE_RAN`'
        name = f'$work "x" \'y\' {run};z'
        where = (tmp_path.resolve() / 'x\ntouch $PROBE_RAN' / 'y\ttouch'
                 / f'{{a,b}} {run} "x" \'y\';z')
        where.mkdir(parents=True)
        log = tmp_path / 'argv.jsonl'
        probe_home = tmp_path / 'home'
        (probe_home / '.tmux').mkdir(parents=True)
        (probe_home / '.tmux' / 'tmux.conf').touch()
        probe_bin = tmp_path / 'bin'
        probe_bin.mkdir()
        recorder = probe_bin / 'hive'
        recorder.write_text(
            f'#!{sys.executable}\n'
            'import json, sys\n'
            f'with open({str(log)!r}, "a") as out:\n'
            '    out.write(json.dumps(sys.argv[1:]) + "\\n")\n')
        recorder.chmod(0o755)
        probe_env = {
            **os.environ,
            'HOME': str(probe_home),
            'PATH': f'{probe_bin}{os.pathsep}{os.environ["PATH"]}',
            'PROBE_RAN': str(ran),
        }
        probe_env.pop('TMUX', None)
        probe_env.pop('TMUX_PANE', None)

        def tmux(*argv):
            return tmux_probe(*argv, env=probe_env)

        def recorded():
            if not log.exists():
                return set()
            return {tuple(json.loads(line))
                    for line in log.read_text().splitlines()}

        def settled(target):
            # Before tmux 3.7 a new pane can report no directory for a
            # moment.
            return _wait_until(
                lambda: hive._tmux_value(target, hive._TMUX_PANE_PATH),
                lambda seen: seen == str(where)) == str(where)

        with patch.object(hive, '_TMUX_DIR', tmp_path / 'hive-tmux'):
            config = hive._write_tmux_config(
                fake_hive, hive._SHELL_PALETTE[0])
        lines = config.read_text().splitlines()

        # Another session comes first, so the hive's id is `$1`: in `"`,
        # the shell reads that as its first argument, which is unset.
        tmux('new-session', '-d', '-s', 'other')
        sid = tmux('new-session', '-d', '-P', '-F', '#{session_id}',
                   '-s', 'infra-0', '-c', str(where),
                   'sleep 300').stdout.strip()
        assert sid == '$1'
        # Commands tmux runs see PROBE_RAN, so a name that ran would show.
        assert tmux('show-environment', '-g', 'PROBE_RAN').stdout == (
            f'PROBE_RAN={ran}\n')
        tmux('source-file', '-t', sid, str(config))
        tmux('rename-session', '-t', sid, name)
        # hive's own tmux calls go to the probe server.
        monkeypatch.setenv('TMUX', f'{tmux_probe.socket},0,0')
        monkeypatch.delenv('TMUX_PANE', raising=False)
        pane = tmux('display-message', '-p', '-t', f'{sid}:0',
                    '#{pane_id}').stdout.strip()
        assert settled(pane)

        # backtick + R and backtick + p, as their keys run them. backtick
        # + r passes the session the same way, after reloading the hive's
        # config from /tmp/hive-tmux, which this test leaves alone.
        for key in ('R', 'p'):
            bind = next(line for line in lines
                        if line.startswith(f'bind {key} run-shell '))
            tmux('run-shell', '-t', pane,
                 bind[bind.index("'") + 1:bind.rindex("'")])
        # status-right's `#()` command: tmux expands it like run-shell's.
        status = next(line for line in lines
                      if line.startswith('set status-right '))
        tmux('run-shell', '-t', pane,
             status[status.index('#(') + 2:status.index(')%H')])
        # The after-new-window and after-select-window hooks, which run in
        # the background.
        window = tmux('new-window', '-d', '-P', '-F', '#{window_id}',
                      '-t', f'{sid}:', '-c', str(where),
                      'sleep 300').stdout.strip()
        assert settled(window)
        tmux('select-window', '-t', window)

        # No client is attached, so `client_name` and `client_width` are
        # empty here; a key or a status line always has a client.
        expected = {
            ('tmux', 'turn-refresh', sid, '--bust-cache'),
            ('tmux', 'refresh-labels', sid),
            ('tmux', 'popup', '--client=', f'--pane={pane}',
             'hive', 'tmux', 'pairs', sid),
            ('tmux', 'status-context', sid, pane),
            ('tmux', 'label-window', '--new', window),
            ('tmux', 'label-window', window),
            ('tmux', 'turn-refresh', sid, '--if-idle'),
        }
        assert _wait_until(recorded, lambda seen: expected <= seen) == expected

        # What hive reads for them, by id: the directory and the name come
        # back as tmux has them.
        assert hive._tmux_value(window, hive._TMUX_NEW_PANE_PATH) == (
            str(where))
        with patch.object(hive, '_tmux_label_window') as label:
            hive.cmd_tmux(argparse.Namespace(
                tmux_action='label-window', pane_path=None,
                window_id=window, new=True))
        label.assert_called_once_with(str(where), window)
        with patch.object(hive, '_tmux_status_context') as context:
            hive._tmux_session_status_context(sid, pane, '80')
        context.assert_called_once_with(
            str(where), '80', name, '2', client_activity=None)
        assert not ran.exists()


@pytest.mark.skipif(shutil.which('tmux') is None, reason='tmux not installed')
class TestPaneEnvironmentProbe:
    """End-to-end probe: the `-e` args we generate actually reach the pane's
    process environment (ADR-0063 review finding P1)."""

    def test_env_args_reach_pane_process_env(self, tmp_path, tmux_probe):
        ws = tmp_path / 'infra' / 'widget-7'
        ws.mkdir(parents=True)
        env_args = hive._tmux_env_args(
            ws.parent, 'infra', hive._SHELL_PALETTE[0], '7')
        tmux_probe('new-session', '-d', '-s', 'probe', '-c', str(ws),
                   *env_args)
        pid = tmux_probe('display-message', '-p', '-t', 'probe',
                         '#{pane_pid}').stdout.strip()

        # tmux knows the pid once it forks; until the pane's shell is
        # exec'd, ps shows that process with the tmux server's environment.
        pane_env = _wait_until(
            lambda: subprocess.run(['ps', 'eww', '-p', pid],
                                   capture_output=True, text=True,
                                   timeout=_PROBE_DEADLINE).stdout,
            lambda seen: f'HIVE_ROOT={ws.parent.resolve()}' in seen)
        assert 'HIVE_NUMBER=7' in pane_env
        assert 'HIVE_NAME=infra' in pane_env
        assert f'HIVE_ROOT={ws.parent.resolve()}' in pane_env


# --- run-dsl status integration ----------------------------------------------


def _write_sidecar(acc_runs_dir, name, *, work_dir, status=None,
                   heartbeat_age=None, program='channel-plan-implement-review',
                   objective='Fix thing', created_at='2026-05-15T00:00:00Z'):
    """Create a fake run-dsl sidecar dir under ``acc_runs_dir``.

    - ``status``: None (no status.json — running/interrupted), True (success),
      or False (failure).
    - ``heartbeat_age``: seconds since now for the heartbeat timestamp. None
      means no runtime.json.
    """
    sidecar = acc_runs_dir / name
    sidecar.mkdir(parents=True)
    (sidecar / 'manifest.json').write_text(json.dumps({
        'tool': 'run-dsl',
        'objective': objective,
        'work_dir': str(work_dir),
        'program': program,
        'created_at': created_at,
    }))
    if status is not None:
        (sidecar / 'status.json').write_text(json.dumps({
            'completed': True,
            'success': status,
            'timestamp': '2026-05-15T01:00:00Z',
        }))
    if heartbeat_age is not None:
        hb = datetime.fromtimestamp(time.time() - heartbeat_age).isoformat()
        (sidecar / 'runtime.json').write_text(json.dumps({
            'pid': 12345,
            'started_at': hb,
            'last_heartbeat_at': hb,
        }))
    return sidecar


class TestClassifyRunState:
    def test_status_success_true(self, tmp_path):
        sc = _write_sidecar(tmp_path, 's', work_dir=tmp_path, status=True)
        assert hive._classify_run_state(sc) == 'succeeded'

    def test_status_success_false(self, tmp_path):
        sc = _write_sidecar(tmp_path, 's', work_dir=tmp_path, status=False)
        assert hive._classify_run_state(sc) == 'failed'

    def test_no_status_fresh_heartbeat_running(self, tmp_path):
        sc = _write_sidecar(tmp_path, 's', work_dir=tmp_path,
                            status=None, heartbeat_age=10)
        assert hive._classify_run_state(sc) == 'running'

    def test_no_status_stale_heartbeat_interrupted(self, tmp_path):
        sc = _write_sidecar(tmp_path, 's', work_dir=tmp_path,
                            status=None, heartbeat_age=hive._RUN_HEARTBEAT_TTL + 10)
        assert hive._classify_run_state(sc) == 'interrupted'

    def test_no_status_no_runtime_interrupted(self, tmp_path):
        sc = _write_sidecar(tmp_path, 's', work_dir=tmp_path,
                            status=None, heartbeat_age=None)
        assert hive._classify_run_state(sc) == 'interrupted'


class TestSubtreeRunStates:
    def test_no_acc_runs_dir_returns_empty(self, tmp_path):
        ws = tmp_path / 'widget-1'
        ws.mkdir()
        with patch.object(hive, '_ACC_RUNS_DIR', tmp_path / 'nonexistent'):
            assert hive._subtree_run_states(ws) == []

    def test_workspace_with_no_runs_returns_empty(self, tmp_path):
        acc = tmp_path / 'acc-runs'
        acc.mkdir()
        ws = tmp_path / 'widget-1'
        ws.mkdir()
        _write_sidecar(acc, 's', work_dir=tmp_path / 'other', status=True)
        with patch.object(hive, '_ACC_RUNS_DIR', acc):
            assert hive._subtree_run_states(ws) == []

    def test_picks_most_recent_run_per_work_dir(self, tmp_path):
        acc = tmp_path / 'acc-runs'
        acc.mkdir()
        ws = tmp_path / 'widget-1'
        ws.mkdir()
        old = _write_sidecar(acc, 'old', work_dir=ws, status=False,
                             objective='Old run')
        os.utime(old / 'manifest.json', (1000, 1000))
        _write_sidecar(acc, 'new', work_dir=ws, status=True,
                       objective='New run')
        with patch.object(hive, '_ACC_RUNS_DIR', acc):
            runs = hive._subtree_run_states(ws)
        assert len(runs) == 1
        assert runs[0]['state'] == 'succeeded'
        assert runs[0]['objective'] == 'New run'

    def test_local_clone_gets_its_own_row(self, tmp_path):
        # The whole point of the subtree walk: work in .local/<repo> is the
        # workspace's work, but it is a different work_dir and must not be
        # collapsed into the root's row.
        acc = tmp_path / 'acc-runs'
        acc.mkdir()
        ws = tmp_path / 'widget-1'
        (ws / '.local' / 'corpus').mkdir(parents=True)
        _write_sidecar(acc, 'root', work_dir=ws, status=True)
        _write_sidecar(acc, 'clone', work_dir=ws / '.local' / 'corpus',
                       status=False)
        with patch.object(hive, '_ACC_RUNS_DIR', acc):
            runs = hive._subtree_run_states(ws)
        by_subpath = {r['subpath']: r['state'] for r in runs}
        assert by_subpath == {'': 'succeeded', '.local/corpus': 'failed'}

    def test_sibling_workspace_is_not_a_subtree_match(self, tmp_path):
        # 'widget-10' starts with 'widget-1' as a string but is not under it.
        acc = tmp_path / 'acc-runs'
        acc.mkdir()
        ws = tmp_path / 'widget-1'
        ws.mkdir()
        (tmp_path / 'widget-10').mkdir()
        _write_sidecar(acc, 's', work_dir=tmp_path / 'widget-10', status=False)
        with patch.object(hive, '_ACC_RUNS_DIR', acc):
            assert hive._subtree_run_states(ws) == []


class TestWorkspaceLiveRuns:
    def test_counts_live_run_at_workspace_root(self, tmp_path):
        acc = tmp_path / 'acc-runs'
        acc.mkdir()
        ws = tmp_path / 'widget-1'
        ws.mkdir()
        _write_sidecar(acc, 's', work_dir=ws, heartbeat_age=10)
        with patch.object(hive, '_ACC_RUNS_DIR', acc):
            assert len(hive._workspace_live_runs(ws)) == 1

    def test_counts_live_run_inside_local_clone(self, tmp_path):
        acc = tmp_path / 'acc-runs'
        acc.mkdir()
        ws = tmp_path / 'widget-1'
        (ws / '.local' / 'corpus').mkdir(parents=True)
        _write_sidecar(acc, 's', work_dir=ws / '.local' / 'corpus',
                       heartbeat_age=10)
        with patch.object(hive, '_ACC_RUNS_DIR', acc):
            runs = hive._workspace_live_runs(ws)
        assert [r['subpath'] for r in runs] == ['.local/corpus']

    def test_terminal_states_are_not_live(self, tmp_path):
        acc = tmp_path / 'acc-runs'
        acc.mkdir()
        ws = tmp_path / 'widget-1'
        ws.mkdir()
        _write_sidecar(acc, 'ok', work_dir=ws, status=True)
        _write_sidecar(acc, 'bad', work_dir=ws, status=False)
        _write_sidecar(acc, 'stale', work_dir=ws,
                       heartbeat_age=hive._RUN_HEARTBEAT_TTL + 100)
        with patch.object(hive, '_ACC_RUNS_DIR', acc):
            assert hive._workspace_live_runs(ws) == []

    def test_stale_runtime_mtime_is_pruned_without_reading(self, tmp_path):
        # The prefilter is the reason this is cheap enough for every relabel.
        # A live run rewrites runtime.json each heartbeat, so an old mtime
        # means not-live even if the JSON inside claims a fresh heartbeat.
        acc = tmp_path / 'acc-runs'
        acc.mkdir()
        ws = tmp_path / 'widget-1'
        ws.mkdir()
        sc = _write_sidecar(acc, 's', work_dir=ws, heartbeat_age=1)
        os.utime(sc / 'runtime.json', (1000, 1000))
        with patch.object(hive, '_ACC_RUNS_DIR', acc):
            assert hive._workspace_live_runs(ws) == []

    def test_fresh_mtime_with_stale_heartbeat_still_rejected(self, tmp_path):
        # The prefilter only widens the candidate set; last_heartbeat_at
        # remains the authority, so an over-included sidecar is still dropped.
        acc = tmp_path / 'acc-runs'
        acc.mkdir()
        ws = tmp_path / 'widget-1'
        ws.mkdir()
        _write_sidecar(acc, 's', work_dir=ws,
                       heartbeat_age=hive._RUN_HEARTBEAT_TTL + 1)
        with patch.object(hive, '_ACC_RUNS_DIR', acc):
            assert hive._workspace_live_runs(ws) == []


class TestRunStateLabelSuffix:
    def test_single_live_run_returns_bare_dot(self, tmp_path):
        acc = tmp_path / 'acc-runs'
        acc.mkdir()
        ws = tmp_path / 'widget-1'
        ws.mkdir()
        _write_sidecar(acc, 's', work_dir=ws, heartbeat_age=10)
        with patch.object(hive, '_ACC_RUNS_DIR', acc):
            assert hive._run_state_label_suffix(ws) == '●'

    def test_concurrent_live_runs_are_counted(self, tmp_path):
        acc = tmp_path / 'acc-runs'
        acc.mkdir()
        ws = tmp_path / 'widget-1'
        (ws / '.local' / 'corpus').mkdir(parents=True)
        (ws / '.local' / 'homepage').mkdir(parents=True)
        _write_sidecar(acc, 'a', work_dir=ws, heartbeat_age=10)
        _write_sidecar(acc, 'b', work_dir=ws / '.local' / 'corpus',
                       heartbeat_age=10)
        _write_sidecar(acc, 'c', work_dir=ws / '.local' / 'homepage',
                       heartbeat_age=10)
        with patch.object(hive, '_ACC_RUNS_DIR', acc):
            assert hive._run_state_label_suffix(ws) == '●3'

    def test_failed_no_longer_surfaces(self, tmp_path):
        # Terminal states are history — the popup names the clone and error.
        acc = tmp_path / 'acc-runs'
        acc.mkdir()
        ws = tmp_path / 'widget-1'
        ws.mkdir()
        _write_sidecar(acc, 's', work_dir=ws, status=False)
        with patch.object(hive, '_ACC_RUNS_DIR', acc):
            assert hive._run_state_label_suffix(ws) == ''

    def test_interrupted_no_longer_surfaces(self, tmp_path):
        # An interrupted run means "we stopped watching", not "act on this",
        # and it never expired — the old indicator became permanent decor.
        acc = tmp_path / 'acc-runs'
        acc.mkdir()
        ws = tmp_path / 'widget-1'
        ws.mkdir()
        _write_sidecar(acc, 's', work_dir=ws,
                       heartbeat_age=hive._RUN_HEARTBEAT_TTL + 100)
        with patch.object(hive, '_ACC_RUNS_DIR', acc):
            assert hive._run_state_label_suffix(ws) == ''

    def test_succeeded_returns_empty(self, tmp_path):
        acc = tmp_path / 'acc-runs'
        acc.mkdir()
        ws = tmp_path / 'widget-1'
        ws.mkdir()
        _write_sidecar(acc, 's', work_dir=ws, status=True)
        with patch.object(hive, '_ACC_RUNS_DIR', acc):
            assert hive._run_state_label_suffix(ws) == ''

    def test_no_runs_returns_empty(self, tmp_path):
        ws = tmp_path / 'widget-1'
        ws.mkdir()
        with patch.object(hive, '_ACC_RUNS_DIR', tmp_path / 'nonexistent'):
            assert hive._run_state_label_suffix(ws) == ''

    def test_sibling_workspace_run_does_not_leak(self, tmp_path):
        acc = tmp_path / 'acc-runs'
        acc.mkdir()
        ws = tmp_path / 'widget-1'
        ws.mkdir()
        (tmp_path / 'widget-10').mkdir()
        _write_sidecar(acc, 's', work_dir=tmp_path / 'widget-10',
                       heartbeat_age=10)
        with patch.object(hive, '_ACC_RUNS_DIR', acc):
            assert hive._run_state_label_suffix(ws) == ''


class TestTmuxRunsPopup:
    def test_empty_hive_shows_no_runs_message(self, fake_hive, tmp_path, capsys):
        with patch.object(hive, '_ACC_RUNS_DIR', tmp_path / 'nonexistent'):
            hive._tmux_runs(fake_hive)
        out = capsys.readouterr().out
        assert 'Runs in' in out
        assert 'no run-dsl runs' in out

    def test_lists_workspaces_with_runs(self, fake_hive, tmp_path, capsys):
        acc = tmp_path / 'acc-runs'
        acc.mkdir()
        _write_sidecar(acc, 'a', work_dir=fake_hive / 'widget-1',
                       status=True, program='channel-review',
                       objective='Review the thing')
        _write_sidecar(acc, 'b', work_dir=fake_hive / 'widget-2',
                       heartbeat_age=5, program='channel-brainstorm',
                       objective='Brainstorm thing')
        with patch.object(hive, '_ACC_RUNS_DIR', acc):
            hive._tmux_runs(fake_hive)
        out = capsys.readouterr().out
        assert 'widget-1' in out and 'succeeded' in out
        assert 'widget-2' in out and 'running' in out
        assert 'channel-review' in out
        assert 'Brainstorm thing' in out

    def test_omits_workspaces_without_runs(self, fake_hive, tmp_path, capsys):
        acc = tmp_path / 'acc-runs'
        acc.mkdir()
        _write_sidecar(acc, 'a', work_dir=fake_hive / 'widget-2', status=True)
        with patch.object(hive, '_ACC_RUNS_DIR', acc):
            hive._tmux_runs(fake_hive)
        out = capsys.readouterr().out
        assert 'widget-2' in out
        # widget-1 and widget-3 have no runs — must not appear in the body.
        # (The "Runs in <hive>" header itself doesn't mention workspace names.)
        body = out.split('\n', 2)[-1] if '\n' in out else out
        assert 'widget-1' not in body
        assert 'widget-3' not in body

    def test_local_clone_row_is_named_by_subpath(self, fake_hive, tmp_path,
                                                 capsys):
        # Terminal states moved here from the window label, so the row has to
        # identify which clone failed — 'widget-1' alone would not.
        acc = tmp_path / 'acc-runs'
        acc.mkdir()
        clone = fake_hive / 'widget-1' / '.local' / 'corpus'
        clone.mkdir(parents=True)
        _write_sidecar(acc, 'a', work_dir=fake_hive / 'widget-1', status=True)
        _write_sidecar(acc, 'b', work_dir=clone, status=False,
                       objective='Corpus run blew up')
        with patch.object(hive, '_ACC_RUNS_DIR', acc):
            hive._tmux_runs(fake_hive)
        out = capsys.readouterr().out
        assert 'widget-1/.local/corpus' in out
        assert 'failed' in out and 'Corpus run blew up' in out
        assert 'succeeded' in out


class TestLabelWindowRunSuffix:
    def test_appends_running_suffix(self, tmp_path):
        ws = tmp_path / 'widget-1'
        (ws / '.git').mkdir(parents=True)
        acc = tmp_path / 'acc-runs'
        acc.mkdir()
        _write_sidecar(acc, 's', work_dir=ws, heartbeat_age=10)

        renames = []

        def fake_run(cmd, **kw):
            if cmd[:2] == ['tmux', 'rename-window']:
                renames.append(cmd[-1])
            return MagicMock(returncode=0, stdout='')

        def fake_git_out(args, cwd=None):
            if args[:2] == ['rev-parse', '--show-toplevel']:
                return str(ws)
            if args[:2] == ['rev-parse', '--abbrev-ref']:
                return 'main'
            return None

        with patch.object(hive, '_TMUX_DIR', tmp_path / 'hive-tmux'), \
             patch.object(hive, '_ACC_RUNS_DIR', acc), \
             patch.object(hive, '_git_out', side_effect=fake_git_out), \
             patch.object(hive, '_default_branch', return_value='main'), \
             patch.object(hive.subprocess, 'run', side_effect=fake_run):
            hive._tmux_label_window(str(ws), '@1')

        assert renames == ['widget-1 ●']

    def test_no_suffix_when_no_run(self, tmp_path):
        ws = tmp_path / 'widget-1'
        (ws / '.git').mkdir(parents=True)

        renames = []

        def fake_run(cmd, **kw):
            if cmd[:2] == ['tmux', 'rename-window']:
                renames.append(cmd[-1])
            return MagicMock(returncode=0, stdout='')

        def fake_git_out(args, cwd=None):
            if args[:2] == ['rev-parse', '--show-toplevel']:
                return str(ws)
            if args[:2] == ['rev-parse', '--abbrev-ref']:
                return 'main'
            return None

        with patch.object(hive, '_TMUX_DIR', tmp_path / 'hive-tmux'), \
             patch.object(hive, '_ACC_RUNS_DIR', tmp_path / 'no-such-dir'), \
             patch.object(hive, '_git_out', side_effect=fake_git_out), \
             patch.object(hive, '_default_branch', return_value='main'), \
             patch.object(hive.subprocess, 'run', side_effect=fake_run):
            hive._tmux_label_window(str(ws), '@1')

        assert renames == ['widget-1']


# --- Day / night mode ---------------------------------------------------------


class TestDayPalette:
    def test_every_entry_has_day_variant(self):
        required = {'rgb', 'c256',
                    'primary', 'background', 'foreground', 'inactive_bg'}
        for color in hive._SHELL_PALETTE:
            assert required <= set(color['day']), \
                f'missing day fields in {color["name"]}'

    def test_day_hex_fields_are_hex(self):
        for color in hive._SHELL_PALETTE:
            for key in ('primary', 'background', 'foreground', 'inactive_bg'):
                val = color['day'][key]
                assert val.startswith('#') and len(val) == 7

    def test_palette_for_mode_night_is_identity(self):
        color = hive._SHELL_PALETTE[0]
        assert hive._palette_for_mode(color, 'night') is color

    def test_palette_for_mode_day_overrides_style_fields(self):
        color = hive._SHELL_PALETTE[0]
        day = hive._palette_for_mode(color, 'day')
        assert day['name'] == color['name']
        assert day['background'] == color['day']['background']
        assert day['c256'] == color['day']['c256']
        assert day['rgb'] == color['day']['rgb']


class TestAppearanceMode:
    def _stub_defaults(self, tmp_path, monkeypatch, script):
        bindir = tmp_path / 'bin'
        bindir.mkdir(exist_ok=True)
        stub = bindir / 'defaults'
        stub.write_text(script)
        stub.chmod(0o755)
        monkeypatch.setenv('PATH', str(bindir))

    def _no_sources(self, tmp_path, monkeypatch):
        monkeypatch.setenv('PATH', str(tmp_path / 'empty'))
        monkeypatch.setenv('XDG_CACHE_HOME', str(tmp_path / 'cache'))
        return tmp_path / 'cache' / 'term-theme'

    def test_dark_appearance_is_night(self, tmp_path, monkeypatch):
        self._stub_defaults(tmp_path, monkeypatch, '#!/bin/bash\necho Dark\n')
        assert hive._appearance_mode() == 'night'

    def test_light_appearance_is_day(self, tmp_path, monkeypatch):
        self._stub_defaults(tmp_path, monkeypatch, '#!/bin/bash\nexit 1\n')
        assert hive._appearance_mode() == 'day'

    def test_state_file_fallback(self, tmp_path, monkeypatch):
        state = self._no_sources(tmp_path, monkeypatch)
        state.mkdir(parents=True)
        (state / 'mode').write_text('day\n')
        assert hive._appearance_mode() == 'day'

    def test_defaults_to_night_without_sources(self, tmp_path, monkeypatch):
        self._no_sources(tmp_path, monkeypatch)
        assert hive._appearance_mode() == 'night'

    def test_invalid_state_file_is_night(self, tmp_path, monkeypatch):
        state = self._no_sources(tmp_path, monkeypatch)
        state.mkdir(parents=True)
        (state / 'mode').write_text('dusk\n')
        assert hive._appearance_mode() == 'night'


class TestDayStyling:
    def test_style_pairs_match_generated_config(self, fake_hive):
        color = hive._SHELL_PALETTE[1]
        conf = hive._generate_tmux_config(fake_hive, color)
        for _, opt, val in hive._style_option_pairs(color):
            assert f'set {opt} "{val}"' in conf

    def test_day_palette_drives_status_bar(self, fake_hive):
        night = hive._SHELL_PALETTE[0]
        day = hive._palette_for_mode(night, 'day')
        conf = hive._generate_tmux_config(fake_hive, day)
        assert day['background'] in conf
        assert day['c256'] in conf
        # The night hexes must be fully replaced.
        for key in ('primary', 'background', 'foreground', 'inactive_bg'):
            assert night[key] not in conf


class TestTmuxRestyle:
    def test_restyles_hive_sessions_for_day(self, tmp_path, monkeypatch):
        hive_root = tmp_path / 'infra'
        hive_root.mkdir()
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            m = MagicMock()
            if cmd[:3] == ['tmux', '-u', 'list-sessions']:
                # `1` and `$work` are hive sessions renamed to names that
                # tmux would read as a window index and a session id.
                m.stdout, m.returncode = (
                    '$0\tinfra-0\n$1\t1\n$2\tplain\n$3\t$work\n', 0)
            elif cmd[:3] == ['tmux', '-u', 'show-environment']:
                session = cmd[cmd.index('-t') + 1]
                if session in ('$0', '$1', '$3'):
                    m.stdout, m.returncode = f'HIVE_ROOT={hive_root}\n', 0
                else:
                    m.stdout, m.returncode = (
                        'unknown variable: HIVE_ROOT\n', 1)
            else:
                m.stdout, m.returncode = '', 0
            return m

        monkeypatch.setattr(hive, '_appearance_mode', lambda: 'day')
        with patch.object(hive, '_TMUX_DIR', tmp_path / 'hive-tmux'), \
             patch.object(hive, '_load_apiary', return_value=[hive_root]), \
             patch.object(hive.subprocess, 'run', side_effect=fake_run):
            hive._tmux_restyle()

        day = hive._palette_for_mode(hive._SHELL_PALETTE[0], 'day')
        style_sets = [c for c in calls if c[:2] == ['tmux', 'set']]
        for target in ('$0', '$1', '$3'):
            assert ['tmux', 'set', '-t', target, 'status-style',
                    f'bg={day["background"]},fg={day["foreground"]}'
                    ] in style_sets
        env_sets = [c for c in calls if c[:2] == ['tmux', 'set-environment']]
        assert ['tmux', 'set-environment', '-t', '$3',
                'HIVE_COLOR_256', day['c256']] in env_sets
        # Every session is targeted by its id; the non-hive one ($2) is
        # never styled.
        assert {c[3] for c in style_sets + env_sets} == {'$0', '$1', '$3'}
        # Only the hive session's config is (re)generated.
        assert [p.name for p in (tmp_path / 'hive-tmux').iterdir()] == [
            'infra.conf']

    def test_restyle_rewrites_config_for_reload_binding(
            self, tmp_path, monkeypatch):
        # backtick+r sources /tmp/hive-tmux/<name>.conf. After a restyle
        # that file must carry the new mode's palette — otherwise the
        # documented reload reverts the status bar to the palette from
        # session creation.
        hive_root = tmp_path / 'infra'
        hive_root.mkdir()
        tmux_dir = tmp_path / 'hive-tmux'
        night = hive._SHELL_PALETTE[0]

        def fake_run(cmd, **kwargs):
            m = MagicMock()
            if cmd[:3] == ['tmux', '-u', 'list-sessions']:
                # Two sessions of the same hive share one config file.
                m.stdout, m.returncode = '$0\tinfra-0\n$1\tinfra-1\n', 0
            elif cmd[:3] == ['tmux', '-u', 'show-environment']:
                m.stdout, m.returncode = f'HIVE_ROOT={hive_root}\n', 0
            else:
                m.stdout, m.returncode = '', 0
            return m

        monkeypatch.setattr(hive, '_appearance_mode', lambda: 'day')
        write = MagicMock(side_effect=hive._write_tmux_config)
        with patch.object(hive, '_TMUX_DIR', tmux_dir), \
             patch.object(hive, '_load_apiary', return_value=[hive_root]):
            # The config a night-mode _tmux_start would have left behind.
            hive._write_tmux_config(hive_root, night)
            with patch.object(hive, '_write_tmux_config', write), \
                 patch.object(hive.subprocess, 'run', side_effect=fake_run):
                hive._tmux_restyle()

        conf = (tmux_dir / 'infra.conf').read_text()
        day = hive._palette_for_mode(night, 'day')
        assert day['background'] in conf
        # The night palette is fully replaced in the reload source.
        for key in ('primary', 'background', 'foreground', 'inactive_bg'):
            assert night[key] not in conf
        assert write.call_count == 1  # deduped across the session group

    def test_no_tmux_server_is_a_noop(self, monkeypatch):
        def fake_run(cmd, **kwargs):
            m = MagicMock()
            m.stdout, m.returncode = '', 1
            return m

        monkeypatch.setattr(hive, '_appearance_mode', lambda: 'day')
        with patch.object(hive.subprocess, 'run', side_effect=fake_run) as p:
            hive._tmux_restyle()
        assert p.call_count == 1  # only the list-sessions probe


class TestPopupCliRouting:
    """End-to-end argv routing for `hive tmux popup`.

    The pre-existing dispatch tests build a Namespace by hand and call
    cmd_tmux directly, so they shared the parser's bug instead of
    catching it: popup's REMAINDER positional was named 'command', the
    same dest as the top-level subparsers, so parsing overwrote the
    subcommand name and main()'s chain silently matched nothing. Every
    backtick popup binding was a no-op. These tests go through the real
    parser and main().
    """

    ARGV = ['hive', 'tmux', 'popup',
            '--client', '/dev/ttys002', '--pane', '%63',
            '--cwd', '/hives/workingal/wg-2',
            'hive', 'tmux', 'pairs', 'workingal-0']

    def test_argv_reaches_tmux_popup_with_the_command(self, monkeypatch):
        monkeypatch.setattr(sys, 'argv', self.ARGV)
        with patch.object(hive, '_tmux_popup') as fn:
            hive.main()
        fn.assert_called_once_with(
            '/hives/workingal/wg-2',
            ['hive', 'tmux', 'pairs', 'workingal-0'],
            client='/dev/ttys002', pane='%63')

    def test_subcommand_name_survives_parsing(self, monkeypatch):
        """The regression itself: args.command must stay 'tmux'."""
        monkeypatch.setattr(sys, 'argv', self.ARGV)
        with patch.object(hive, 'cmd_tmux') as fn:
            hive.main()
        args = fn.call_args[0][0]
        assert args.command == 'tmux'
        assert args.popup_command == ['hive', 'tmux', 'pairs', 'workingal-0']

    def test_unroutable_command_is_loud(self, monkeypatch, capsys):
        """A future dest collision must fail, not exit 0 doing nothing."""
        monkeypatch.setattr(sys, 'argv', ['hive', 'status'])
        with patch.object(hive, 'cmd_status'):
            with patch.object(hive.argparse.ArgumentParser, 'parse_args',
                              return_value=hive.argparse.Namespace(
                                  color=False, command=['not', 'a', 'name'])):
                with pytest.raises(SystemExit) as exc:
                    hive.main()
        assert exc.value.code == 2
        assert 'Unroutable' in capsys.readouterr().err


class TestPopupSizing:
    def test_wrapped_lines_count_their_real_rows(self):
        # 150 visible columns inside a 60-wide popup (58 usable) = 3 rows.
        assert hive._wrapped_rows('x' * 150, 60) == 3

    def test_blank_and_short_lines_take_one_row_each(self):
        assert hive._wrapped_rows('a\n\nbb\n', 60) == 3

    def test_ansi_colour_does_not_consume_columns(self):
        plain = 'y' * 40
        coloured = f'\033[31m{plain}\033[0m'
        assert hive._wrapped_rows(coloured, 60) == 1
        assert hive._wrapped_rows(coloured, 60) == hive._wrapped_rows(plain, 60)

    def test_long_handoff_line_does_not_overflow_the_popup(self):
        """The shape from the real pair listing that scrolled off the top."""
        text = '\n'.join([
            'Turn pairs in workingal-0',
            '  pair - 1:reviewer + 2:implementer #745 docs: define plan',
            '            handoff unrecognized (7m ago): Addressed the review '
            'at `00a571e237e8c93a1afaa7b82c50d7706da68968`; CI is in flight',
        ])
        pop_w = 97
        rows = hive._wrapped_rows(text, pop_w)
        assert rows > len(text.splitlines())  # the wrap is actually counted
        naive = len(text.splitlines()) + 2
        assert rows + 2 > naive
