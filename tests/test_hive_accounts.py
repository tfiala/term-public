"""Tests for hive's per-hive claude/codex accounts and launchers.

hive.py runs as a subprocess with its own HOME and fake `claude` and `codex`
executables, so argv, environment and exec are the real ones.
"""
from __future__ import annotations

import json
import os
import pty
import select
import shutil
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

HIVE = Path(__file__).resolve().parents[1] / 'scripts' / 'hive.py'
sys.path.insert(0, str(HIVE.parent))

import hive  # noqa: E402

# A login is a `logged-in` file in the home the CLI was pointed at. Anything
# that is not a login/logout/status command is a session: it reports itself.
# FAKE_WHO at a login is the account that claude's status then names there.
# A status command leaves a `status-asked` file in its home.
FAKE_CLI = r'''#!{python}
import json, os, sys
from pathlib import Path
name, args = Path(sys.argv[0]).name, sys.argv[1:]
home_env = {{'claude': 'CLAUDE_CONFIG_DIR', 'codex': 'CODEX_HOME'}}[name]
home = Path(os.environ[home_env])
mark = home / 'logged-in'
status = {{'claude': ['auth', 'status'], 'codex': ['login', 'status']}}[name]
login = {{'claude': ['auth', 'login'], 'codex': ['login']}}[name]
logout = {{'claude': ['auth', 'logout'], 'codex': ['logout']}}[name]
if args == status:
    (home / 'status-asked').touch()
    if os.environ.get('FAKE_STATUS'):
        print(os.environ['FAKE_STATUS'])
        sys.exit(int(os.environ.get('FAKE_STATUS_EXIT', '0')))
    if name == 'claude':
        who = {{'email': 'owner@example.com', 'orgName': 'Acme'}}
        if (home / 'who').exists():
            who = json.loads((home / 'who').read_text())
        print(json.dumps({{'loggedIn': mark.exists(),
                          'authMethod': 'claude.ai', **who}}))
    elif mark.exists():
        print('Logged in using ChatGPT', file=sys.stderr)
    else:
        print('Not logged in', file=sys.stderr)
    sys.exit(0 if mark.exists() else 1)
if args == ['app-server', 'daemon', 'stop']:
    with open(home / 'daemon-stops', 'a') as stops:
        stops.write('logged in\n' if mark.exists() else 'logged out\n')
    sys.exit(int(os.environ.get('FAKE_DAEMON_EXIT', '0')))
if args == logout:
    mark.unlink()
    sys.exit(0)
if args[:len(login)] == login:
    (home / 'login-args').write_text(json.dumps(args[len(login):]))
    (home / 'login-env').write_text(json.dumps(sorted(os.environ)))
    if os.environ.get('FAKE_LOGIN') == 'hang':
        import time
        time.sleep(30)
    if os.environ.get('FAKE_LOGIN') == 'fail':
        sys.exit(3)
    if os.environ.get('FAKE_LOGIN') != 'abandon':
        mark.write_text(sys.stdin.read())
    if os.environ.get('FAKE_WHO'):
        (home / 'who').write_text(os.environ['FAKE_WHO'])
    sys.exit(0)
print(json.dumps({{'cli': name, 'args': args, 'home': str(home),
                  'cwd': os.getcwd(), 'env': sorted(os.environ)}}))
sys.exit(7)
'''


class World:
    """A HOME with two apiary hives that share a leaf name, and a third."""

    def __init__(self, root: Path):
        self.home = root / 'home'
        self.bin = root / 'bin'
        self.bin.mkdir(parents=True)
        for name in ('claude', 'codex'):
            fake = self.bin / name
            fake.write_text(FAKE_CLI.format(python=sys.executable))
            fake.chmod(0o755)
        self.hives = {}
        for rel in ('acme/infra', 'globex/infra', 'solo'):
            path = self.home / 'src' / rel
            (path / 'repo-1').mkdir(parents=True)
            self.hives[rel] = path
        self.config = self.home / '.config' / 'hive' / 'apiary.json'
        self.config.parent.mkdir(parents=True)
        self.write({'hives': [f'~/src/{rel}' for rel in self.hives]})

    def write(self, data: object) -> None:
        self.config.write_text(json.dumps(data))

    def data(self) -> dict:
        return json.loads(self.config.read_text())

    def accounts(self) -> dict:
        return self.data().get('accounts', {})

    def run(self, *args: str, cwd: Path | None = None, stdin: str = '',
            **env: str) -> subprocess.CompletedProcess:
        base = {'HOME': str(self.home), 'PATH': f'{self.bin}:/usr/bin:/bin'}
        return subprocess.run(
            [sys.executable, str(HIVE), *args], input=stdin,
            capture_output=True, text=True, env={**base, **env},
            cwd=cwd or self.hives['acme/infra'] / 'repo-1')

    def ok(self, *args: str, **kw) -> str:
        r = self.run(*args, **kw)
        assert r.returncode == 0, r.stderr
        return r.stdout

    def refused(self, *args: str, **kw) -> str:
        r = self.run(*args, **kw)
        assert r.returncode == 1, (r.returncode, r.stdout, r.stderr)
        return r.stderr

    def session(self, *args: str, **kw) -> dict:
        """Launch, and return what the fake session saw of itself."""
        r = self.run(*args, **kw)
        assert r.returncode == 7, r.stderr   # the CLI's own exit status
        return json.loads(r.stdout)

    def account_home(self, rel: str, cli: str) -> Path:
        entry = self.accounts()[f'~/src/{rel}'][cli]
        return Path(entry['home'].replace('~', str(self.home), 1))

    def clone(self, rel: str, url: str, name: str = 'repo-1') -> None:
        """Make a member repo of a hive, with ``url`` as its origin."""
        repo = self.hives[rel] / name
        subprocess.run(['git', 'init', '-q', str(repo)], check=True)
        subprocess.run(['git', '-C', str(repo), 'config',
                        'remote.origin.url', url], check=True)

    def login_as(self, rel: str, email: str, org: str | None = None) -> None:
        """Log a hive in to claude as ``email``: its personal account, or its
        account in ``org``."""
        who = {'email': email, 'orgName': org or f"{email}'s Organization"}
        self.ok('apiary', 'login', 'claude', '--hive', rel,
                FAKE_WHO=json.dumps(who))


@pytest.fixture
def world(tmp_path):
    return World(tmp_path.resolve())


class TestLogin:
    @pytest.mark.parametrize('cli', ['claude', 'codex'])
    def test_records_a_home_and_no_credential(self, world, cli):
        out = world.ok('apiary', 'login', cli, stdin='the-token')
        assert list(world.accounts()) == ['~/src/acme/infra']
        home = world.account_home('acme/infra', cli)
        assert (home / 'logged-in').read_text() == 'the-token'
        assert home.is_relative_to(world.config.parent / 'accounts')
        assert 'the-token' not in world.config.read_text() + out

    def test_home_and_the_directories_above_it_are_private(self, world):
        old = os.umask(0o002)
        try:
            world.ok('apiary', 'login', 'claude')
        finally:
            os.umask(old)
        home = world.account_home('acme/infra', 'claude')
        assert [stat.S_IMODE(d.stat().st_mode) for d in (
            home, home.parent, home.parent.parent)] == [0o700] * 3
        assert home.parent.parent == world.config.parent / 'accounts'

    def test_private_directories_behind_a_symlinked_config_dir(self, world):
        real = world.home / 'dotfiles'
        world.config.parent.rename(real)
        world.config.parent.symlink_to(real)
        old = os.umask(0o002)
        try:
            world.ok('apiary', 'login', 'claude')
        finally:
            os.umask(old)
        home = world.account_home('acme/infra', 'claude')
        assert [stat.S_IMODE(d.stat().st_mode) for d in (
            home, home.parent, home.parent.parent)] == [0o700] * 3

    def test_unwritable_config_dir_is_not_a_traceback(self, world):
        world.config.parent.chmod(0o500)
        try:
            err = world.refused('apiary', 'login', 'claude')
        finally:
            world.config.parent.chmod(0o700)
        assert 'Cannot set up' in err and 'Traceback' not in err

    def test_config_keeps_its_mode_and_leaves_nothing_behind(self, world):
        world.config.chmod(0o600)
        world.ok('apiary', 'login', 'claude')
        assert stat.S_IMODE(world.config.stat().st_mode) == 0o600
        assert sorted(p.name for p in world.config.parent.iterdir()) == [
            '.apiary.lock', 'accounts', 'apiary.json']

    def test_relogin_uses_the_recorded_home(self, world):
        own = world.home / 'elsewhere'
        world.write({**world.data(), 'accounts': {
            '~/src/acme/infra': {'claude': {'home': '~/elsewhere'}}}})
        world.ok('apiary', 'login', 'claude')
        assert (own / 'logged-in').exists()
        assert world.account_home('acme/infra', 'claude') == own

    @pytest.mark.parametrize('status', [
        {'loggedIn': True, 'authMethod': 'api_key_helper'},
        {'loggedIn': True, 'authMethod': 'api_key',
         'apiKeySource': 'ANTHROPIC_API_KEY'},
        {'loggedIn': True, 'authMethod': 'oauth_token'},
        {'loggedIn': True, 'authMethod': 'third_party'},
        {'loggedIn': True, 'authMethod': 'oauth_token',
         'apiKeySource': '/login managed key'},
        {'loggedIn': True},
    ])
    def test_only_the_homes_own_login_counts(self, world, status):
        err = world.refused('apiary', 'login', 'claude',
                            FAKE_STATUS=json.dumps(status))
        assert 'not on its own login' in err
        assert world.accounts() == {}

    def test_console_login_counts(self, world):
        world.ok('apiary', 'login', 'claude', FAKE_STATUS=json.dumps({
            'loggedIn': True, 'authMethod': 'api_key',
            'apiKeySource': '/login managed key'}))
        assert world.accounts()

    def test_interrupt_is_not_a_traceback(self, world):
        process = subprocess.Popen(
            [sys.executable, str(HIVE), 'apiary', 'login', 'claude'],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, start_new_session=True,
            cwd=world.hives['solo'],
            env={'HOME': str(world.home), 'FAKE_LOGIN': 'hang',
                 'PATH': f'{world.bin}:/usr/bin:/bin'})
        deadline = time.time() + 20
        while (not list(world.config.parent.glob('accounts/*/*/login-args'))
               and time.time() < deadline):
            time.sleep(0.05)
        os.killpg(process.pid, signal.SIGINT)
        _, err = process.communicate(timeout=20)
        assert process.returncode == 1
        assert 'claude login interrupted' in err
        assert world.accounts() == {}

    def test_parallel_logins_are_all_recorded(self, world):
        hives = {f'p{i}': world.home / 'src' / f'p{i}' for i in range(8)}
        for path in hives.values():
            path.mkdir()
        world.write({'hives': [str(p) for p in hives.values()]})
        running = [subprocess.Popen(
            [sys.executable, str(HIVE), 'apiary', 'login', 'codex'],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, cwd=path,
            env={'HOME': str(world.home), 'PATH': f'{world.bin}:/usr/bin:/bin'}
        ) for path in hives.values()]
        assert [p.wait(timeout=60) for p in running] == [0] * len(hives)
        assert set(world.accounts()) == {f'~/src/{name}' for name in hives}

    def test_unwritable_config_is_not_a_traceback(self, world):
        world.config.unlink()
        real = world.config.parent / 'missing' / 'apiary.json'
        real.parent.mkdir()
        real.write_text(json.dumps({'hives': ['~/src/acme/infra']}))
        world.config.symlink_to(real)
        real.parent.chmod(0o500)
        try:
            err = world.refused('apiary', 'login', 'codex')
        finally:
            real.parent.chmod(0o700)
        assert 'Cannot write' in err and 'Traceback' not in err

    def test_symlinked_config_stays_one(self, world):
        real = world.home / 'dotfiles.json'
        world.config.rename(real)
        world.config.symlink_to(real)
        world.ok('apiary', 'login', 'claude')
        assert world.config.is_symlink()
        assert 'accounts' in json.loads(real.read_text())

    def test_clis_are_independent(self, world):
        world.ok('apiary', 'login', 'claude')
        assert set(world.accounts()['~/src/acme/infra']) == {'claude'}
        world.ok('apiary', 'login', 'codex')
        assert set(world.accounts()['~/src/acme/infra']) == {'claude', 'codex'}
        assert (world.account_home('acme/infra', 'claude')
                != world.account_home('acme/infra', 'codex'))

    def test_hives_with_one_leaf_name_get_their_own_homes(self, world):
        for rel in ('acme/infra', 'globex/infra'):
            world.ok('apiary', 'login', 'claude', '--hive', rel)
        assert (world.account_home('acme/infra', 'claude')
                != world.account_home('globex/infra', 'claude'))

    @pytest.mark.parametrize('argv', [
        ('claude', '--', '--console'),
        ('claude', '--hive', 'acme/infra', '--', '--console'),
        ('--hive', 'acme/infra', 'claude', '--', '--console'),
    ])
    def test_passes_login_arguments_on(self, world, argv):
        world.ok('apiary', 'login', *argv)
        home = world.account_home('acme/infra', 'claude')
        assert json.loads((home / 'login-args').read_text()) == ['--console']

    @pytest.mark.parametrize('how', ['fail', 'abandon'])
    def test_unconfirmed_login_records_nothing(self, world, how):
        world.refused('apiary', 'login', 'claude', FAKE_LOGIN=how)
        assert world.accounts() == {}

    def test_failed_relogin_is_reported(self, world):
        world.ok('apiary', 'login', 'claude')
        before = world.accounts()
        assert 'login failed (exit 3)' in world.refused(
            'apiary', 'login', 'claude', FAKE_LOGIN='fail')
        assert world.accounts() == before

    @pytest.mark.parametrize('cli', ['claude', 'codex'])
    def test_unreadable_status_records_nothing(self, world, cli):
        err = world.refused('apiary', 'login', cli, FAKE_STATUS='garbage',
                            FAKE_STATUS_EXIT='5')
        assert 'unreadable' in err
        assert world.accounts() == {}

    def test_failed_login_keeps_a_borrowed_account(self, world):
        world.ok('apiary', 'login', 'claude', '--hive', 'solo')
        world.ok('apiary', 'use', 'claude', 'solo')
        world.refused('apiary', 'login', 'claude', FAKE_LOGIN='fail')
        assert world.accounts()['~/src/acme/infra'] == {
            'claude': {'use': '~/src/solo'}}

    def test_login_replaces_a_borrowed_account(self, world):
        world.ok('apiary', 'login', 'claude', '--hive', 'solo')
        world.ok('apiary', 'use', 'claude', 'solo')
        out = world.ok('apiary', 'login', 'claude')
        assert 'No longer uses the account of ~/src/solo' in out
        assert 'home' in world.accounts()['~/src/acme/infra']['claude']

    @pytest.mark.parametrize('cli', ['claude', 'codex'])
    def test_overriding_environment_does_not_reach_login(self, world, cli):
        drop = hive._AGENT_CLIS[cli].drop_env
        world.ok('apiary', 'login', cli, KEEP_ME='1',
                 **{name: 'x' for name in drop})
        home = world.account_home('acme/infra', cli)
        seen = json.loads((home / 'login-env').read_text())
        assert 'KEEP_ME' in seen and not set(drop) & set(seen)

    def test_missing_cli(self, world):
        (world.bin / 'codex').unlink()
        assert 'codex is not installed' in world.refused(
            'apiary', 'login', 'codex')
        assert world.accounts() == {}


class TestUse:
    def test_one_login_serves_both_hives(self, world):
        world.ok('apiary', 'login', 'claude', '--hive', 'solo')
        world.ok('apiary', 'use', 'claude', 'solo')
        mine = world.session('claude')
        theirs = world.session('claude', cwd=world.hives['solo'])
        assert mine['home'] == theirs['home']

    def test_is_per_cli(self, world):
        for cli in ('claude', 'codex'):
            world.ok('apiary', 'login', cli, '--hive', 'solo')
        world.ok('apiary', 'use', 'codex', 'solo')
        assert 'No claude account' in world.refused('claude')
        assert world.session('codex')['cli'] == 'codex'

    def test_follows_a_chain(self, world):
        world.ok('apiary', 'login', 'claude', '--hive', 'solo')
        world.ok('apiary', 'use', 'claude', 'solo', '--hive', 'globex/infra')
        world.ok('apiary', 'use', 'claude', 'globex/infra')
        assert (world.session('claude')['home']
                == str(world.account_home('solo', 'claude')))

    def test_other_without_an_account_is_refused(self, world):
        err = world.refused('apiary', 'use', 'claude', 'solo')
        assert 'hive apiary login claude --hive ~/src/solo' in err
        assert world.accounts() == {}

    def test_itself_is_refused(self, world):
        world.refused('apiary', 'use', 'claude', 'acme/infra')
        assert world.accounts() == {}

    def test_loop_is_refused(self, world):
        world.ok('apiary', 'login', 'claude', '--hive', 'solo')
        world.ok('apiary', 'use', 'claude', 'solo', '--hive', 'globex/infra')
        world.ok('apiary', 'use', 'claude', 'globex/infra')
        before = world.accounts()
        err = world.refused('apiary', 'use', 'claude', 'acme/infra',
                            '--hive', 'globex/infra')
        assert 'already uses' in err
        assert world.accounts() == before

    def test_own_login_is_not_orphaned(self, world):
        for rel in ('solo', 'acme/infra'):
            world.ok('apiary', 'login', 'claude', '--hive', rel)
        err = world.refused('apiary', 'use', 'claude', 'solo')
        assert 'hive apiary logout claude --hive ~/src/acme/infra' in err

    def test_shared_name_is_refused_not_guessed(self, world):
        err = world.refused('apiary', 'login', 'claude', '--hive', 'infra')
        assert '~/src/acme/infra' in err and '~/src/globex/infra' in err
        assert world.accounts() == {}

    def test_shared_name_is_not_taken_from_the_directory(self, world):
        world.refused('apiary', 'login', 'claude', '--hive', 'infra',
                      cwd=world.home / 'src' / 'globex')
        world.ok('apiary', 'login', 'claude', '--hive', './infra',
                 cwd=world.home / 'src' / 'globex')
        assert list(world.accounts()) == ['~/src/globex/infra']

    def test_hive_listed_twice_is_one_hive(self, world):
        (world.home / 'alias').symlink_to(world.hives['solo'])
        world.write({'hives': ['~/src/solo', '~/alias']})
        world.ok('apiary', 'login', 'claude', '--hive', '~/src/solo')

    def test_unknown_hive(self, world):
        for spec in ('nope', '~no-such-user-here/x'):
            assert f'Not in the apiary: {spec}' in world.refused(
                'apiary', 'use', 'claude', spec)

    def test_hand_edited_loop_is_no_account(self, world):
        world.write({**world.data(), 'accounts': {
            '~/src/acme/infra': {'claude': {'use': '~/src/solo'}},
            '~/src/solo': {'claude': {'use': '~/src/acme/infra'}}}})
        assert 'which has none' in world.refused('claude')


class TestLaunch:
    @pytest.mark.parametrize('cli', ['claude', 'codex'])
    @pytest.mark.parametrize('args', [
        [],
        ['--help'],
        ['-h'],
        ['--version'],
        ['--resume', '--', '--color', '--apiary'],
        ['-p', 'a prompt with spaces', ''],
        ['exec', '--hive', 'solo', '$HOME', '*'],
    ])
    def test_arguments_arrive_untouched(self, world, cli, args):
        world.ok('apiary', 'login', cli)
        seen = world.session(cli, *args)
        assert (seen['cli'], seen['args']) == (cli, args)

    @pytest.mark.parametrize('cli', ['claude', 'codex'])
    def test_home_and_cwd(self, world, cli):
        world.ok('apiary', 'login', cli)
        seen = world.session(cli)
        assert seen['home'] == str(world.account_home('acme/infra', cli))
        assert seen['cwd'] == str(world.hives['acme/infra'] / 'repo-1')

    @pytest.mark.parametrize('cli', ['claude', 'codex'])
    def test_overriding_environment_is_dropped_and_named(self, world, cli):
        world.ok('apiary', 'login', cli)
        spec = hive._AGENT_CLIS[cli]
        r = world.run(cli, **{spec.home_env: '/elsewhere', 'KEEP_ME': '1'},
                      **{name: 'secret-value' for name in spec.drop_env})
        seen = json.loads(r.stdout)
        assert not set(spec.drop_env) & set(seen['env'])
        assert 'KEEP_ME' in seen['env']
        assert seen['home'] == str(world.account_home('acme/infra', cli))
        assert all(name in r.stderr for name in spec.drop_env)
        assert 'secret-value' not in r.stderr

    def test_nothing_is_said_when_nothing_is_dropped(self, world):
        world.ok('apiary', 'login', 'claude')
        assert world.run('claude').stderr == ''

    def test_works_below_a_hive_member(self, world):
        # A .local/ clone, or a nested group of checkouts, is still this hive.
        world.ok('apiary', 'login', 'claude')
        deep = world.hives['acme/infra'] / 'repo-1' / '.local' / 'other'
        deep.mkdir(parents=True)
        subprocess.run(['git', 'init', '-q', str(deep)], check=True)
        assert (world.session('claude', cwd=deep)['home']
                == str(world.account_home('acme/infra', 'claude')))

    def test_no_account_names_both_ways_to_set_one(self, world):
        err = world.refused('claude')
        assert 'No claude account for ~/src/acme/infra' in err
        assert 'hive apiary login claude --hive ~/src/acme/infra' in err
        assert ('hive apiary use claude <other> --hive ~/src/acme/infra'
                in err)

    def test_dead_login_names_the_owner_to_log_in(self, world):
        world.ok('apiary', 'login', 'claude', '--hive', 'solo')
        world.ok('apiary', 'use', 'claude', 'solo')
        (world.account_home('solo', 'claude') / 'logged-in').unlink()
        err = world.refused('claude')
        assert 'hive apiary login claude --hive ~/src/solo' in err

    def test_missing_home_is_refused(self, world):
        world.ok('apiary', 'login', 'codex')
        home = world.account_home('acme/infra', 'codex')
        home.rename(home.with_name('moved'))
        assert 'not logged in' in world.refused(
            'codex', FAKE_STATUS='cannot read home', FAKE_STATUS_EXIT='5')

    def test_unknown_status_still_launches(self, world):
        world.ok('apiary', 'login', 'claude')
        assert world.session('claude', FAKE_STATUS='garbage')['args'] == []

    def test_hint_can_be_pasted(self, world):
        (world.home / 'src' / 'my hive').mkdir()
        world.write({'hives': ['~/src/my hive']})
        err = world.refused('claude', cwd=world.home / 'src' / 'my hive')
        assert "hive apiary login claude --hive ~/'src/my hive'" in err

    def test_another_credential_is_refused(self, world):
        world.ok('apiary', 'login', 'claude')
        err = world.refused('claude', FAKE_STATUS=json.dumps(
            {'loggedIn': True, 'authMethod': 'oauth_token'}))
        assert 'not on its own login but on oauth_token' in err

    def test_outside_the_apiary(self, world):
        assert 'Not inside an apiary hive' in world.refused(
            'claude', cwd=world.home)

    def test_apiary_flag_is_refused(self, world):
        r = world.run('--apiary', 'claude')
        assert r.returncode == 2
        assert 'takes no hive options' in r.stderr

    def test_color_flag(self, world):
        world.ok('apiary', 'login', 'claude')
        assert world.session('--color', 'claude', 'x')['args'] == ['x']

    def test_missing_cli(self, world):
        world.ok('apiary', 'login', 'codex')
        (world.bin / 'codex').unlink()
        assert 'codex is not installed' in world.refused('codex')


class TestSharedConfig:
    @pytest.fixture
    def claude_home(self, world):
        source = world.home / '.claude'
        for skill in ('mine', 'synced', '.hidden'):
            (source / 'skills' / skill).mkdir(parents=True)
        (source / 'settings.json').write_text('{}')
        (source / 'CLAUDE.md').write_text('rules')
        (source / '.credentials.json').write_text('never linked')
        (source / 'projects').mkdir()
        world.ok('apiary', 'login', 'claude')
        return world.account_home('acme/infra', 'claude')

    def test_links_settings_and_skills_only(self, world, claude_home):
        links = {str(p.relative_to(claude_home)): os.readlink(p)
                 for p in claude_home.rglob('*') if p.is_symlink()}
        source = world.home / '.claude'
        assert links == {name: str(source / name) for name in (
            'CLAUDE.md', 'settings.json', 'skills/mine')}

    @pytest.mark.parametrize('settings, named', [
        ({'apiKeyHelper': 'x'}, 'apiKeyHelper'),
        ({'awsAuthRefresh': 'x'}, 'awsAuthRefresh'),
        ({'awsCredentialExport': 'x'}, 'awsCredentialExport'),
        ({'gcpAuthRefresh': 'x'}, 'gcpAuthRefresh'),
        ({'env': {'ANTHROPIC_API_KEY': 'secret-value'}},
         'env.ANTHROPIC_API_KEY'),
        ({'env': {'ANTHROPIC_BASE_URL': 'secret-value'}},
         'env.ANTHROPIC_BASE_URL'),
    ])
    def test_overriding_settings_are_refused(
            self, world, claude_home, settings, named):
        (world.home / '.claude' / 'settings.json').write_text(
            json.dumps(settings))
        for command in (['claude'], ['apiary', 'login', 'claude']):
            err = world.refused(*command)
            assert named in err and 'secret-value' not in err

    @pytest.mark.parametrize('text', ['{', '[]', '{"env": 1}'])
    def test_unusable_settings_are_refused(self, world, claude_home, text):
        (world.home / '.claude' / 'settings.json').write_text(text)
        assert 'Cannot read' in world.refused('claude')

    def test_other_settings_are_fine(self, world, claude_home):
        (world.home / '.claude' / 'settings.json').write_text(
            '{"env": {"EDITOR": "vi"}, "theme": "dark"}')
        world.session('claude')

    def test_nothing_is_linked_through_an_accounts_own_link(
            self, world, claude_home):
        mine = world.home / 'mine'
        mine.mkdir()
        (claude_home / 'skills' / 'mine').unlink()
        (claude_home / 'skills').rmdir()
        (claude_home / 'skills').symlink_to(mine)
        world.session('claude')
        assert list(mine.iterdir()) == []

    @pytest.mark.parametrize('kind', ['file', 'dangling'])
    def test_odd_skills_entry_does_not_stop_a_launch(
            self, world, claude_home, kind):
        (claude_home / 'skills' / 'mine').unlink()
        (claude_home / 'skills').rmdir()
        if kind == 'file':
            (claude_home / 'skills').write_text('x')
        else:
            (claude_home / 'skills').symlink_to('/no/such/dir')
        world.session('claude')

    def test_codex_config_stays_per_account(self, world):
        source = world.home / '.codex'
        (source / 'skills' / '.system').mkdir(parents=True)
        for name in ('AGENTS.md', 'config.toml', 'auth.json'):
            (source / name).write_text('x')
        world.ok('apiary', 'login', 'codex')
        home = world.account_home('acme/infra', 'codex')
        assert [p.name for p in home.rglob('*') if p.is_symlink()] == [
            'AGENTS.md']

    def test_launch_picks_up_new_and_removed_skills(self, world, claude_home):
        skills = world.home / '.claude' / 'skills'
        (skills / 'new').mkdir()
        (skills / 'mine').rmdir()
        world.session('claude')
        assert [p.name for p in (claude_home / 'skills').iterdir()] == ['new']

    def test_account_version_is_kept(self, world, claude_home):
        (claude_home / 'settings.json').unlink()
        (claude_home / 'settings.json').write_text('{"own": 1}')
        own = claude_home / 'skills' / 'elsewhere'
        own.symlink_to('/no/such/skill')   # dangling, but not ours
        world.session('claude')
        assert (claude_home / 'settings.json').read_text() == '{"own": 1}'
        assert own.is_symlink()
        assert (world.home / '.claude' / 'settings.json').read_text() == '{}'


class TestLogout:
    def test_logs_the_home_out_and_forgets_it(self, world):
        world.ok('apiary', 'login', 'claude')
        world.ok('apiary', 'login', 'codex')
        home = world.account_home('acme/infra', 'claude')
        world.ok('apiary', 'logout', 'claude')
        assert not (home / 'logged-in').exists()
        assert set(world.accounts()['~/src/acme/infra']) == {'codex'}

    def test_codex_daemon_is_stopped_after_login_and_logout(self, world):
        world.ok('apiary', 'login', 'codex')
        stops = world.account_home('acme/infra', 'codex') / 'daemon-stops'
        world.ok('apiary', 'logout', 'codex')
        assert stops.read_text() == 'logged in\nlogged out\n'

    def test_daemon_that_will_not_stop_is_named(self, world):
        r = world.run('apiary', 'login', 'codex', FAKE_DAEMON_EXIT='1')
        assert r.returncode == 0
        assert 'codex app-server daemon stop' in r.stderr

    def test_dropping_a_borrowed_account_keeps_the_owner(self, world):
        world.ok('apiary', 'login', 'claude', '--hive', 'solo')
        world.ok('apiary', 'use', 'claude', 'solo')
        world.ok('apiary', 'logout', 'claude')
        assert set(world.accounts()) == {'~/src/solo'}
        assert (world.account_home('solo', 'claude') / 'logged-in').exists()

    def test_lent_account_is_refused(self, world):
        world.ok('apiary', 'login', 'claude', '--hive', 'solo')
        world.ok('apiary', 'use', 'claude', 'solo')
        assert '~/src/acme/infra' in world.refused(
            'apiary', 'logout', 'claude', '--hive', 'solo')
        assert (world.account_home('solo', 'claude') / 'logged-in').exists()

    def test_no_account(self, world):
        world.refused('apiary', 'logout', 'claude')


class TestApiaryConfig:
    def test_add_and_remove_keep_accounts(self, world):
        world.ok('apiary', 'login', 'claude')
        before = world.accounts()
        (world.home / 'src' / 'extra').mkdir()
        extra = str(world.home / 'src' / 'extra')
        world.ok('apiary', 'add', extra)
        assert world.accounts() == before
        world.ok('apiary', 'remove', extra)
        assert world.accounts() == before

    def test_remove_refuses_a_hive_that_holds_a_login(self, world):
        world.ok('apiary', 'login', 'claude', '--hive', 'solo')
        err = world.refused('apiary', 'remove', str(world.hives['solo']))
        assert 'hive apiary logout claude --hive ~/src/solo' in err
        assert '~/src/solo' in world.data()['hives']

    def test_remove_forgets_a_borrowed_account(self, world):
        world.ok('apiary', 'login', 'claude', '--hive', 'solo')
        world.ok('apiary', 'use', 'claude', 'solo')
        world.ok('apiary', 'remove', str(world.hives['acme/infra']))
        assert set(world.accounts()) == {'~/src/solo'}

    def test_unrelated_keys_survive(self, world):
        world.write({**world.data(), 'future': {'x': 1}})
        world.ok('apiary', 'login', 'claude')
        assert world.data()['future'] == {'x': 1}

    @pytest.mark.parametrize('accounts', [
        [],
        {'~/src/solo': []},
        {'~/src/solo': {'claude': 'x'}},
        {'~/src/solo': {'claude': {}}},
        {'~/src/solo': {'claude': {'home': 1}}},
        {'~/src/solo': {'claude': {'token': 'x'}}},
        {'~/src/solo': {'other': {'home': 'x'}}},
        {'~/src/solo': {'claude': {'home': 'x', 'use': 'y'}}},
    ])
    def test_malformed_accounts_are_refused(self, world, accounts):
        world.write({**world.data(), 'accounts': accounts})
        assert 'Invalid apiary config' in world.refused('claude')

    def test_config_that_is_not_an_object(self, world):
        world.write([])
        assert 'Invalid apiary config' in world.refused('apiary', 'list')

    @pytest.mark.parametrize('groups', [
        None,
        'GitHub',
        {'GitHub': 'https://github.com/'},
        [['GitHub', 'https://github.com/']],
        [{'label': 'GitHub'}],
        [{'url_prefix': 'https://github.com/'}],
        [{'label': 'GitHub', 'url_prefix': 1}],
        [{'label': '', 'url_prefix': 'https://github.com/'}],
        [{'label': 'GitHub', 'url_prefix': ''}],
        [{'label': 'GitHub', 'url_prefix': ' '}],
        [{'label': 'GitHub', 'host': ''}],
        [{'label': 'GitHub', 'host': ' '}],
        [{'label': 'GitHub', 'host': 1}],
        [{'label': 'GitHub', 'url_prefix': 'https://github.com/', 'host': 'github.com'}],
        [{'label': 'GitHub', 'host': 'github.com', 'extra': 'x'}],
        [{'label': 'GitHub', 'prefix': 'https://github.com/'}],
        '',
        {},
    ])
    def test_malformed_repo_groups_are_refused(self, world, groups):
        world.write({**world.data(), 'repo_groups': groups})
        err = world.refused('apiary', 'accounts')
        assert 'Invalid apiary config' in err
        assert 'repo_groups must be a list of {"label": ' in err

    def test_malformed_repo_groups_do_not_stop_a_launch(self, world):
        world.ok('apiary', 'login', 'claude')
        world.write({**world.data(), 'repo_groups': 'GitHub'})
        assert world.session('claude')['cli'] == 'claude'


FORGES = [
    {'label': 'Forge (home)', 'url_prefix': 'https://git.example.com/'},
    {'label': 'GitHub', 'url_prefix': 'https://github.com/'},
    {'label': 'GitHub', 'url_prefix': 'git@github.com:'},
]


class TestCleanup:
    def test_removes_the_gone_hives_and_keeps_the_rest(self, world):
        shutil.rmtree(world.hives['solo'])
        shutil.rmtree(world.hives['globex/infra'])
        out = world.ok('apiary', 'cleanup', cwd=world.home)
        assert world.data()['hives'] == ['~/src/acme/infra']
        assert 'Removed ~/src/solo (not found)' in out
        assert 'Removed ~/src/globex/infra (not found)' in out

    def test_dry_run_changes_nothing(self, world):
        shutil.rmtree(world.hives['solo'])
        before = world.config.read_bytes()
        out = world.ok('apiary', 'cleanup', '--dry-run', cwd=world.home)
        assert world.config.read_bytes() == before
        assert 'Would remove ~/src/solo (not found)' in out
        assert 'Removed' not in out
        assert 'Dry run: nothing was changed' in out
        world.ok('apiary', 'cleanup', cwd=world.home)
        assert '~/src/solo' not in world.data()['hives']

    def test_dry_run_predicts_what_is_kept(self, world):
        world.ok('apiary', 'login', 'claude', '--hive', 'solo')
        shutil.rmtree(world.hives['solo'])
        before = world.config.read_bytes()
        r = world.run('apiary', 'cleanup', '--dry-run', cwd=world.home)
        assert r.returncode == 1
        assert world.config.read_bytes() == before
        assert 'Would keep ~/src/solo (not found)' in r.stdout
        assert 'hive apiary logout claude --hive ~/src/solo' in r.stdout

    def test_keeps_a_gone_hive_that_holds_a_login(self, world):
        world.ok('apiary', 'login', 'claude', '--hive', 'solo')
        shutil.rmtree(world.hives['solo'])
        shutil.rmtree(world.hives['globex/infra'])
        r = world.run('apiary', 'cleanup', cwd=world.home)
        assert r.returncode == 1
        assert world.data()['hives'] == ['~/src/acme/infra', '~/src/solo']
        assert set(world.accounts()) == {'~/src/solo'}
        assert 'Kept ~/src/solo (not found)' in r.stdout
        assert '~/src/solo has a claude login' in r.stdout
        assert 'hive apiary logout claude --hive ~/src/solo' in r.stdout
        # Once logged out, the next run removes it.
        world.ok('apiary', 'logout', 'claude', '--hive', '~/src/solo',
                 cwd=world.home)
        world.ok('apiary', 'cleanup', cwd=world.home)
        assert world.data()['hives'] == ['~/src/acme/infra']

    def test_keeps_a_gone_hive_that_lends_its_account(self, world):
        world.ok('apiary', 'login', 'codex', '--hive', 'acme/infra')
        world.ok('apiary', 'use', 'codex', 'acme/infra', '--hive', 'solo')
        shutil.rmtree(world.hives['acme/infra'])
        r = world.run('apiary', 'cleanup', cwd=world.home)
        assert r.returncode == 1
        assert ('The codex account of ~/src/acme/infra is used by:\n'
                '    ~/src/solo\n') in r.stdout
        assert '~/src/acme/infra' in world.data()['hives']

    def test_forgets_the_use_links_of_a_removed_hive(self, world):
        world.ok('apiary', 'login', 'claude', '--hive', 'solo')
        world.ok('apiary', 'use', 'claude', 'solo', '--hive', 'globex/infra')
        shutil.rmtree(world.hives['globex/infra'])
        world.ok('apiary', 'cleanup', cwd=world.home)
        assert set(world.accounts()) == {'~/src/solo'}
        assert '~/src/globex/infra' not in world.data()['hives']

    def test_a_chain_of_gone_hives_goes_in_one_run(self, world):
        world.ok('apiary', 'login', 'claude', '--hive', 'solo')
        world.ok('apiary', 'use', 'claude', 'solo', '--hive', 'globex/infra')
        world.ok('apiary', 'use', 'claude', 'globex/infra')
        shutil.rmtree(world.hives['acme/infra'])
        shutil.rmtree(world.hives['globex/infra'])
        dry = world.ok('apiary', 'cleanup', '--dry-run', cwd=world.home)
        assert 'Would remove ~/src/globex/infra' in dry and 'keep' not in dry
        world.ok('apiary', 'cleanup', cwd=world.home)
        assert world.data()['hives'] == ['~/src/solo']
        assert set(world.accounts()) == {'~/src/solo'}

    def test_a_file_where_a_hive_was_is_gone(self, world):
        shutil.rmtree(world.hives['solo'])
        world.hives['solo'].write_text('')
        world.ok('apiary', 'cleanup', cwd=world.home)
        assert '~/src/solo' not in world.data()['hives']

    def test_a_hive_listed_twice_goes_once_and_entirely(self, world):
        world.write({'hives': [*world.data()['hives'], '~/src/solo']})
        shutil.rmtree(world.hives['solo'])
        out = world.ok('apiary', 'cleanup', cwd=world.home)
        assert out.count('Removed ~/src/solo') == 1
        assert '~/src/solo' not in world.data()['hives']

    def test_a_hive_that_cannot_be_checked_is_kept(self, world):
        locked = world.home / 'src' / 'acme'
        locked.chmod(0)
        try:
            listed = world.ok('apiary', 'list', cwd=world.home)
            r = world.run('apiary', 'cleanup', cwd=world.home)
        finally:
            locked.chmod(0o755)
        assert '~/src/acme/infra (cannot be checked)' in listed
        assert r.returncode == 1
        assert 'Kept ~/src/acme/infra (cannot be checked)' in r.stdout
        assert '~/src/acme/infra' in world.data()['hives']

    def test_nothing_to_clean_up(self, world):
        before = world.config.read_bytes()
        out = world.ok('apiary', 'cleanup', cwd=world.home)
        assert out == 'Nothing to clean up: every hive is present\n'
        assert world.config.read_bytes() == before

    def test_no_hives_configured(self, world):
        world.config.unlink()
        assert 'No hives configured' in world.ok('apiary', 'cleanup',
                                                 cwd=world.home)
        assert not world.config.exists()


# A tmux that has one session, `$busy` (id $0), whose HIVE_ROOT is
# FAKE_HIVE_ROOT. tmux can only target a `$`-name by the session's id.
FAKE_TMUX = r"""#!{python}
import os, sys
args = sys.argv[1:]
if args == ['-u', 'list-sessions', '-F',
            '#{{session_id}}\t#{{session_name}}']:
    print('$0\t$busy')
elif args[:2] == ['-u', 'show-environment'] and args[3] == '$0':
    print('HIVE_ROOT=' + os.environ['FAKE_HIVE_ROOT'])
else:
    sys.exit(1)
"""


class TestMove:
    def test_moves_the_directory_and_its_record(self, world):
        world.ok('apiary', 'login', 'claude', '--hive', 'acme/infra')
        home = world.account_home('acme/infra', 'claude')
        world.ok('apiary', 'use', 'claude', 'acme/infra', '--hive', 'solo')
        new = world.home / 'src' / 'moved'
        out = world.ok('apiary', 'move', 'acme/infra', str(new),
                       cwd=world.home)
        assert 'Moved ~/src/acme/infra to ~/src/moved' in out
        assert 'Its claude account entries moved with it' in out
        assert not world.hives['acme/infra'].exists()
        assert (new / 'repo-1').is_dir()
        assert world.data()['hives'] == [
            '~/src/moved', '~/src/globex/infra', '~/src/solo']
        assert world.accounts()['~/src/moved']['claude']['home'] == (
            f'~/{home.relative_to(world.home)}')
        assert world.accounts()['~/src/solo'] == {
            'claude': {'use': '~/src/moved'}}
        assert '~/src/acme/infra' not in world.accounts()
        # Its sessions, and the hive that uses it, still reach its login.
        for hive in (new, world.hives['solo']):
            seen = world.session('claude', cwd=hive / 'repo-1')
            assert seen['home'] == str(home)

    def test_other_use_links_are_left_alone(self, world):
        world.ok('apiary', 'login', 'claude', '--hive', 'solo')
        world.ok('apiary', 'login', 'claude', '--hive', 'globex/infra')
        world.ok('apiary', 'use', 'claude', 'solo')
        world.ok('apiary', 'move', 'globex/infra',
                 str(world.home / 'src' / 'globex' / 'moved'), cwd=world.home)
        assert world.accounts()['~/src/acme/infra'] == {
            'claude': {'use': '~/src/solo'}}

    def test_a_new_hive_at_the_old_path_gets_a_login_of_its_own(self, world):
        world.ok('apiary', 'login', 'claude', '--hive', 'acme/infra')
        moved_home = world.account_home('acme/infra', 'claude')
        world.ok('apiary', 'move', 'acme/infra', str(world.home / 'src' / 'c'),
                 cwd=world.home)
        (world.hives['acme/infra'] / 'repo-1').mkdir(parents=True)
        world.ok('apiary', 'add', str(world.hives['acme/infra']))
        world.ok('apiary', 'login', 'claude', stdin='the-new-one')
        new_home = world.account_home('acme/infra', 'claude')
        assert new_home != moved_home
        assert new_home.parent.name == moved_home.parent.name + '-2'
        assert (moved_home / 'logged-in').read_text() == ''
        world.ok('apiary', 'logout', 'claude')
        assert (moved_home / 'logged-in').exists()
        assert (world.session('claude', cwd=world.home / 'src' / 'c')['home']
                == str(moved_home))

    def test_moves_into_a_new_parent_by_path(self, world):
        (world.home / 'src' / 'acme' / 'gh').mkdir()
        new = world.home / 'src' / 'acme' / 'gh' / 'infra'
        world.ok('apiary', 'move', '~/src/acme/infra', str(new),
                 cwd=world.home)
        assert world.data()['hives'][0] == '~/src/acme/gh/infra'
        assert (new / 'repo-1').is_dir()

    def test_a_hive_already_moved_by_hand_moves_only_its_record(self, world):
        world.ok('apiary', 'login', 'codex', '--hive', 'solo')
        new = world.home / 'src' / 'solo-2'
        world.hives['solo'].rename(new)
        out = world.ok('apiary', 'move', 'solo', str(new), cwd=world.home)
        assert ('~/src/solo was already moved: the apiary now has it at '
                '~/src/solo-2') in out
        assert world.data()['hives'][2] == '~/src/solo-2'
        assert list(world.accounts()) == ['~/src/solo-2']

    @pytest.mark.parametrize('target, reason', [
        ('src/globex/infra', 'Already in apiary: ~/src/globex/infra'),
        ('src/solo/sub', 'Overlaps existing hive ~/src/solo'),
        ('src', 'Overlaps existing hive'),
        ('src/acme/infra/repo-2', 'Cannot move ~/src/acme/infra into itself'),
        ('src/acme/infra', '~/src/acme/infra is already there'),
        ('src/acme/infra/../infra', '~/src/acme/infra is already there'),
        ('nowhere/infra', 'Not a directory: ~/nowhere'),
        ('src/taken', 'Already exists: ~/src/taken'),
    ])
    def test_refusals_change_nothing(self, world, target, reason):
        (world.home / 'src' / 'taken').mkdir()
        before = world.config.read_bytes()
        err = world.refused('apiary', 'move', 'acme/infra',
                            str(world.home / target), cwd=world.home)
        assert reason in err
        assert world.config.read_bytes() == before
        assert (world.hives['acme/infra'] / 'repo-1').is_dir()

    def test_a_failed_write_after_the_move_says_how_to_finish(self, world):
        new = world.home / 'src' / 'other'
        world.config.parent.chmod(0o500)
        try:
            err = world.refused('apiary', 'move', 'solo', str(new),
                                cwd=world.home)
        finally:
            world.config.parent.chmod(0o700)
        assert 'Cannot write' in err
        assert ('~/src/solo is at ~/src/other now, but the apiary still has '
                'it at the old path. Run the same move again') in err
        assert world.data()['hives'][2] == '~/src/solo'
        out = world.ok('apiary', 'move', 'solo', str(new), cwd=world.home)
        assert 'was already moved' in out
        assert world.data()['hives'][2] == '~/src/other'

    def test_refuses_when_neither_path_is_there(self, world):
        shutil.rmtree(world.hives['solo'])
        err = world.refused('apiary', 'move', 'solo',
                            str(world.home / 'src' / 'other'), cwd=world.home)
        assert 'Neither ~/src/solo nor ~/src/other is a directory' in err

    def test_refuses_a_path_that_still_has_accounts(self, world):
        new = world.home / 'src' / 'new'
        world.write({**world.data(), 'accounts': {
            '~/src/new': {'claude': {'home': '~/old-home'}}}})
        before = world.config.read_bytes()
        err = world.refused('apiary', 'move', 'solo', str(new),
                            cwd=world.home)
        assert 'The apiary still has claude accounts for ~/src/new' in err
        assert world.config.read_bytes() == before
        assert world.hives['solo'].is_dir()
        hint = 'Drop them first: hive apiary logout claude --hive ~/src/new'
        assert hint in err
        world.ok('apiary', 'logout', 'claude', '--hive', '~/src/new',
                 cwd=world.home)
        world.ok('apiary', 'move', 'solo', str(new), cwd=world.home)
        assert world.data()['hives'][2] == '~/src/new'

    def test_leftover_accounts_of_two_clis_are_named_once(self, world):
        world.write({**world.data(), 'accounts': {'~/src/new': {
            'claude': {'home': '~/a'}, 'codex': {'use': '~/src/solo'}}}})
        err = world.refused('apiary', 'move', 'solo',
                            str(world.home / 'src' / 'new'), cwd=world.home)
        assert err.splitlines()[1:] == [
            '  Drop them first:',
            '    hive apiary logout claude --hive ~/src/new',
            '    hive apiary logout codex --hive ~/src/new']

    def test_refuses_a_hive_with_tmux_sessions_open(self, world):
        tmux = world.bin / 'tmux'
        tmux.write_text(FAKE_TMUX.format(python=sys.executable))
        tmux.chmod(0o755)
        err = world.refused('apiary', 'move', 'solo',
                            str(world.home / 'src' / 'other'), cwd=world.home,
                            FAKE_HIVE_ROOT=str(world.hives['solo']))
        assert '~/src/solo has tmux sessions open: $busy' in err
        assert 'hive tmux kill ~/src/solo' in err
        assert world.hives['solo'].is_dir()
        world.ok('apiary', 'move', 'solo', str(world.home / 'src' / 'other'),
                 cwd=world.home, FAKE_HIVE_ROOT=str(world.hives['acme/infra']))

    def test_a_failed_repair_is_said_and_fails_the_move(self, world):
        broken = world.hives['solo'] / 'broken'
        broken.mkdir()
        (broken / '.git').write_text('gitdir: /nonexistent\n')
        new = world.home / 'src' / 'other'
        r = world.run('apiary', 'move', 'solo', str(new), cwd=world.home)
        assert r.returncode == 1
        assert 'Moved ~/src/solo to ~/src/other' in r.stdout
        assert 'git worktree repair failed in broken' in r.stderr
        assert world.data()['hives'][2] == '~/src/other'

    @pytest.mark.parametrize('by_hand', [False, True])
    def test_repairs_worktrees_inside_and_outside(self, world, tmp_path,
                                                  by_hand):
        git = ['git', '-c', 'user.name=t', '-c', 'user.email=t@example.com']

        def repo_at(path: Path) -> None:
            subprocess.run([*git, 'init', '-q', str(path)], check=True)
            subprocess.run([*git, '-C', str(path), 'commit', '-q',
                            '--allow-empty', '-m', 'x'], check=True)

        def worktree(repo: Path, path: Path) -> None:
            subprocess.run([*git, '-C', str(repo), 'worktree', 'add', '-q',
                            '-b', path.name, str(path)], check=True)

        def prunable(main: Path) -> list[str]:
            listed = subprocess.run(
                ['git', '-C', str(main), 'worktree', 'list', '--porcelain'],
                capture_output=True, text=True, check=True).stdout
            return [Path(block.splitlines()[0][len('worktree '):]).name
                    for block in listed.split('\n\n')
                    if '\nprunable' in block]

        hive_dir = world.hives['solo']
        repo, clone = hive_dir / 'repo-1', hive_dir / 'repo-1/.local/clone'
        elsewhere = tmp_path / 'elsewhere'   # a repo outside the hive
        for main in (repo, clone, elsewhere):
            repo_at(main)
        worktree(repo, repo / '.claude' / 'worktrees' / 'inner')
        worktree(repo, hive_dir / 'beside')
        worktree(repo, tmp_path / 'outside')
        worktree(repo, hive_dir / 'deleted')
        shutil.rmtree(hive_dir / 'deleted')   # without `git worktree remove`
        worktree(clone, tmp_path / 'clone-outside')
        worktree(elsewhere, hive_dir / 'of-elsewhere')
        new = world.home / 'src' / 'other'
        if by_hand:
            hive_dir.rename(new)
        world.ok('apiary', 'move', 'solo', str(new), cwd=world.home)
        for path in (new / 'repo-1/.claude/worktrees/inner', new / 'beside',
                     tmp_path / 'outside', tmp_path / 'clone-outside',
                     new / 'of-elsewhere'):
            r = subprocess.run(['git', '-C', str(path), 'status'],
                               capture_output=True, text=True)
            assert r.returncode == 0, (path, r.stderr)
        assert prunable(new / 'repo-1') == ['deleted']
        assert prunable(new / 'repo-1/.local/clone') == []
        assert prunable(elsewhere) == []


class TestDefaultAccount:
    DEFAULT_HOME = '~/.config/hive/accounts/default/{}'

    def default_home(self, world, cli: str) -> Path:
        return world.home / '.config/hive/accounts/default' / cli

    @pytest.mark.parametrize('cli', ['claude', 'codex'])
    def test_login_records_a_home_and_no_credential(self, world, cli):
        out = world.ok('apiary', 'login', cli, '--default', stdin='the-token',
                       cwd=world.home)   # outside any hive
        assert world.data()['default_accounts'] == {
            cli: {'home': self.DEFAULT_HOME.format(cli)}}
        assert world.accounts() == {}
        assert ((self.default_home(world, cli) / 'logged-in').read_text()
                == 'the-token')
        assert 'the-token' not in world.config.read_text() + out
        assert out.splitlines()[-1].startswith(f'✓ The apiary default {cli}:')

    @pytest.mark.parametrize('cli', ['claude', 'codex'])
    def test_a_hive_without_its_own_account_uses_it(self, world, cli):
        world.ok('apiary', 'login', cli, '--default')
        world.ok('apiary', 'login', cli, '--hive', 'solo')
        assert world.session(cli)['home'] == str(self.default_home(world, cli))
        assert (world.session(cli, cwd=world.hives['solo'])['home']
                == str(world.account_home('solo', cli)))

    def test_is_per_cli(self, world):
        world.ok('apiary', 'login', 'codex', '--default')
        assert 'No claude account' in world.refused('claude')
        assert world.session('codex')['home'] == str(
            self.default_home(world, 'codex'))

    def test_can_use_a_hives_account(self, world):
        world.ok('apiary', 'login', 'codex', '--hive', 'solo')
        out = world.ok('apiary', 'use', 'codex', 'solo', '--default')
        assert out == '✓ The apiary default uses the codex account of ~/src/solo\n'
        assert world.data()['default_accounts'] == {
            'codex': {'use': '~/src/solo'}}
        assert world.session('codex')['home'] == str(
            world.account_home('solo', 'codex'))

    def test_a_login_replaces_its_use(self, world):
        world.ok('apiary', 'login', 'codex', '--hive', 'solo')
        world.ok('apiary', 'use', 'codex', 'solo', '--default')
        out = world.ok('apiary', 'login', 'codex', '--default')
        assert 'No longer uses the account of ~/src/solo' in out
        assert world.data()['default_accounts'] == {
            'codex': {'home': self.DEFAULT_HOME.format('codex')}}

    def test_use_refuses_while_it_has_a_login(self, world):
        world.ok('apiary', 'login', 'claude', '--default')
        world.ok('apiary', 'login', 'claude', '--hive', 'solo')
        before = world.config.read_bytes()
        err = world.refused('apiary', 'use', 'claude', 'solo', '--default')
        assert 'The apiary default has a claude login of its own' in err
        assert 'hive apiary logout claude --default' in err
        assert world.config.read_bytes() == before

    def test_only_a_hives_own_account_can_be_used(self, world):
        # Not the default through a hive that has none: that is a detour.
        world.ok('apiary', 'login', 'claude', '--default')
        before = world.config.read_bytes()
        for cli, owner in (('claude', '--hive=globex/infra'),
                           ('codex', '--default')):
            err = world.refused('apiary', 'use', cli, 'solo', owner)
            assert f'~/src/solo has no {cli} account of its own' in err
            assert f'hive apiary login {cli} --hive ~/src/solo' in err
        assert world.config.read_bytes() == before

    def test_logout(self, world):
        world.ok('apiary', 'login', 'claude', '--default')
        out = world.ok('apiary', 'logout', 'claude', '--default')
        assert out.startswith('✓ The apiary default logged out of claude\n')
        assert not (self.default_home(world, 'claude') / 'logged-in').exists()
        assert world.data()['default_accounts'] == {}
        err = world.refused('claude')
        assert 'No claude account for ~/src/acme/infra' in err
        assert 'hive apiary login claude --default' in err

    def test_logout_of_its_use(self, world):
        world.ok('apiary', 'login', 'codex', '--hive', 'solo')
        world.ok('apiary', 'use', 'codex', 'solo', '--default')
        out = world.ok('apiary', 'logout', 'codex', '--default')
        assert out == ('✓ The apiary default no longer uses the codex '
                       'account of ~/src/solo\n')
        assert (world.account_home('solo', 'codex') / 'logged-in').exists()

    def test_logout_without_one(self, world):
        err = world.refused('apiary', 'logout', 'claude', '--default')
        assert 'The apiary default has no claude account' in err
        err = world.refused('apiary', 'logout', 'claude')
        assert '~/src/acme/infra has no claude account of its own' in err

    def test_no_account_names_the_default_as_a_way_to_set_one(self, world):
        err = world.refused('claude')
        assert 'hive apiary login claude --hive ~/src/acme/infra' in err
        assert 'Or set the default:       hive apiary login claude --default' in (
            err)

    def test_dead_login_names_it(self, world):
        world.ok('apiary', 'login', 'claude', '--default')
        (self.default_home(world, 'claude') / 'logged-in').unlink()
        err = world.refused('claude')
        assert 'The claude account of the apiary default is' in err
        assert 'hive apiary login claude --default' in err

    def test_a_hive_it_uses_cannot_log_out_or_leave(self, world):
        world.ok('apiary', 'login', 'claude', '--hive', 'solo')
        world.ok('apiary', 'use', 'claude', 'solo', '--default')
        used_by = ('The claude account of ~/src/solo is used by:\n'
                   '  the apiary default\n'
                   "  Drop the default's use first: hive apiary logout "
                   'claude --default\n')
        assert used_by in world.refused('apiary', 'logout', 'claude',
                                        '--hive', 'solo')
        assert used_by in world.refused('apiary', 'remove',
                                        str(world.hives['solo']))
        shutil.rmtree(world.hives['solo'])
        r = world.run('apiary', 'cleanup', cwd=world.home)
        assert r.returncode == 1 and 'the apiary default' in r.stdout
        assert '~/src/solo' in world.data()['hives']

    def test_a_hive_and_the_default_borrowing_one_hive(self, world):
        world.ok('apiary', 'login', 'claude', '--hive', 'solo')
        world.ok('apiary', 'use', 'claude', 'solo')
        world.ok('apiary', 'use', 'claude', 'solo', '--default')
        err = world.refused('apiary', 'logout', 'claude', '--hive', 'solo')
        assert err.splitlines()[1:3] == ['  ~/src/acme/infra',
                                         '  the apiary default']
        assert 'Traceback' not in world.run(
            'apiary', 'remove', str(world.hives['solo'])).stderr

    def test_a_broken_use_does_not_go_on_to_the_default(self, world):
        # acme uses solo, which has no account of its own: a hand edit, or
        # a logout racing a use. Not the default's login, by a detour.
        world.ok('apiary', 'login', 'claude', '--default')
        world.write({**world.data(), 'accounts': {
            '~/src/acme/infra': {'claude': {'use': '~/src/solo'}}}})
        err = world.refused('claude')
        assert ('~/src/acme/infra uses the claude account of ~/src/solo, '
                'which has none') in err
        assert world.session('claude', cwd=world.hives['globex/infra'])[
            'home'] == str(self.default_home(world, 'claude'))

    @pytest.mark.parametrize('own', ['login', 'use'])
    def test_logout_says_the_hive_now_uses_it(self, world, own):
        world.ok('apiary', 'login', 'codex', '--default')
        if own == 'login':
            world.ok('apiary', 'login', 'codex')
        else:
            world.ok('apiary', 'login', 'codex', '--hive', 'solo')
            world.ok('apiary', 'use', 'codex', 'solo')
        out = world.ok('apiary', 'logout', 'codex')
        assert out.endswith('  It now uses the apiary default codex account\n')
        world.ok('apiary', 'logout', 'codex', '--default')
        world.ok('apiary', 'login', 'codex')
        assert 'apiary default' not in world.ok('apiary', 'logout', 'codex')

    def test_move_carries_its_use_along(self, world):
        world.ok('apiary', 'login', 'codex', '--hive', 'solo')
        world.ok('apiary', 'use', 'codex', 'solo', '--default')
        world.ok('apiary', 'move', 'solo', str(world.home / 'src' / 'solo-2'),
                 cwd=world.home)
        assert world.data()['default_accounts'] == {
            'codex': {'use': '~/src/solo-2'}}
        assert world.session('codex')['home'] == str(
            world.account_home('solo-2', 'codex'))

    def test_removing_hives_keeps_it(self, world):
        world.ok('apiary', 'login', 'claude', '--default')
        world.ok('apiary', 'login', 'codex', '--hive', 'solo')
        world.ok('apiary', 'use', 'codex', 'solo', '--hive', 'globex/infra')
        before = world.data()['default_accounts']
        world.ok('apiary', 'remove', str(world.hives['globex/infra']))
        shutil.rmtree(world.hives['acme/infra'])
        world.ok('apiary', 'cleanup', cwd=world.home)
        assert world.data()['default_accounts'] == before
        assert set(world.accounts()) == {'~/src/solo'}

    def test_listing_puts_the_hives_on_it_under_its_account(self, world):
        who = {'email': 'amy@example.com',
               'orgName': "amy@example.com's Organization"}
        world.ok('apiary', 'login', 'claude', '--default',
                 FAKE_WHO=json.dumps(who))
        world.login_as('solo', 'zed@example.com')
        out = world.ok('apiary', 'accounts')
        claude = out[:out.index('  codex')]
        assert below(claude, '    ✓ amy@example.com') == [
            '~/src/acme/infra', '~/src/globex/infra']
        assert below(claude, '    ✓ zed@example.com') == ['~/src/solo']
        assert 'none' not in claude
        assert below(out[out.index('  codex'):], '      none') == [
            '~/src/acme/infra', '~/src/globex/infra', '~/src/solo']

    def test_listing_tells_an_unnamed_login_by_its_owner(self, world):
        world.ok('apiary', 'login', 'codex', '--default')
        world.ok('apiary', 'login', 'codex', '--hive', 'solo')
        codex = rows(world.ok('apiary', 'accounts').split('  codex\n')[1])
        assert codex == [
            '✓ logged in using chatgpt (the apiary default)',
            '~/src/acme/infra', '~/src/globex/infra',
            '✓ logged in using chatgpt (~/src/solo)', '~/src/solo']

    @pytest.mark.parametrize('default', [
        [],
        {'claude': 'x'},
        {'claude': {}},
        {'claude': {'home': 1}},
        {'claude': {'token': 'x'}},
        {'other': {'home': 'x'}},
    ])
    def test_malformed_default_is_refused(self, world, default):
        world.write({**world.data(), 'default_accounts': default})
        assert 'Invalid apiary config' in world.refused('claude')

    def test_default_and_hive_together_are_a_usage_error(self, world):
        r = world.run('apiary', 'login', 'claude', '--default', '--hive',
                      'solo')
        assert r.returncode == 2 and 'not allowed with' in r.stderr


@pytest.mark.parametrize('url, org', [
    ('https://github.com/Acme/widget', 'acme'),
    ('https://github.com/acme/widget.git', 'acme'),
    ('https://user@git.example.com:3000/acme/widget', 'acme'),
    ('https://git.example.com/acme/sub/widget', 'acme'),
    ('git@github.com:acme/widget.git', 'acme'),
    ('github-acme:acme/widget', 'acme'),   # an ssh config host alias
    ('ssh://git@git.example.com:2222/acme/widget', 'acme'),
    ('https://github.com/widget', None),
    ('/srv/git/acme/widget', None),
    ('../acme/widget', None),
    ('./x:acme/widget', None),
    ('/srv/a:b/acme/widget', None),
    ('file:///srv/git/acme/widget', None),
    ('file://host/srv/acme/widget', None),
    ('ssh:///acme/widget', None),
    ('host:/srv/git/acme/widget', None),   # a directory on the host
    ('me@box:/home/me/widget', None),
    ('ssh://git@[::1/acme/widget', None),   # not a URL urllib can read
    ('https://u@:80/acme/widget', None),
    ('git@[::1]:acme/widget', None),
    ('https://github.com/-x/widget', None),
])
def test_org_name(url, org):
    assert hive._org_name(url) == org


@pytest.mark.parametrize('url', [
    'https://u@host:abc/acme/widget',
    'https://u@:80/acme/widget',
])
def test_an_unreadable_https_origin_still_loses_its_user(url):
    assert 'u@' not in hive._normalize_origin_url(url)


@pytest.mark.parametrize('url', [
    'https://user:p@ss@host:abc/acme/widget',   # an @ in the password
    'https://:secret@host/acme/widget',         # a password, no user
    'http://user:p@ss@host/acme/widget',
])
def test_an_https_origin_loses_its_whole_user_part(url):
    assert hive._normalize_origin_url(url).split('://')[1].startswith(
        'host')


class TestPropertyAccount:
    """acme/infra and solo are in the org acme; globex/infra in globex."""

    @pytest.fixture
    def world(self, world):
        world.clone('acme/infra', 'https://github.com/Acme/infra.git')
        world.clone('solo', 'github-acme:acme/solo')   # an ssh host alias
        world.clone('globex/infra', 'git@github.com:globex/infra')
        return world

    def property_home(self, world, cli: str, name: str = 'acme') -> Path:
        return world.home / f'.config/hive/accounts/property-{name}' / cli

    @pytest.mark.parametrize('cli', ['claude', 'codex'])
    def test_login_records_a_home_and_no_credential(self, world, cli):
        out = world.ok('apiary', 'login', cli, '--property', 'ACME',
                       stdin='the-token', cwd=world.home)
        assert world.data()['property_accounts'] == {'acme': {cli: {
            'home': f'~/.config/hive/accounts/property-acme/{cli}'}}}
        assert world.accounts() == {}
        assert ((self.property_home(world, cli) / 'logged-in').read_text()
                == 'the-token')
        assert 'the-token' not in world.config.read_text() + out
        assert out.startswith(f'Logging property acme in to {cli}\n')
        assert out.splitlines()[-1].startswith(f'✓ Property acme {cli}:')

    def test_its_hives_without_one_of_their_own_use_it(self, world):
        world.ok('apiary', 'login', 'codex', '--property', 'acme')
        world.ok('apiary', 'login', 'codex', '--default')
        world.ok('apiary', 'login', 'codex', '--hive', 'acme/infra')
        home = str(self.property_home(world, 'codex'))
        assert world.session('codex', cwd=world.hives['solo'])['home'] == home
        assert world.session('codex')['home'] == str(
            world.account_home('acme/infra', 'codex'))
        assert world.session('codex', cwd=world.hives['globex/infra'])[
            'home'] == str(world.home / '.config/hive/accounts/default/codex')

    def test_is_per_cli(self, world):
        world.ok('apiary', 'login', 'codex', '--property', 'acme')
        world.ok('apiary', 'login', 'claude', '--default')
        assert world.session('claude', cwd=world.hives['solo'])['home'] == str(
            world.home / '.config/hive/accounts/default/claude')

    def test_a_name_no_hive_is_in_is_refused(self, world):
        before = world.config.read_bytes()
        err = world.refused('apiary', 'login', 'codex', '--property', 'acne')
        assert 'No hive in the apiary has repos in an org named acne' in err
        assert 'Properties: acme, globex' in err
        assert world.config.read_bytes() == before
        assert not (world.home / '.config/hive/accounts').exists()

    def test_can_use_a_hives_account(self, world):
        world.ok('apiary', 'login', 'codex', '--hive', 'globex/infra')
        out = world.ok('apiary', 'use', 'codex', 'globex/infra',
                       '--property', 'acme')
        assert out == ('✓ Property acme uses the codex account of '
                       '~/src/globex/infra\n')
        assert world.data()['property_accounts'] == {
            'acme': {'codex': {'use': '~/src/globex/infra'}}}
        assert world.session('codex', cwd=world.hives['solo'])['home'] == str(
            world.account_home('globex/infra', 'codex'))

    def test_a_hive_it_uses_cannot_log_out_or_leave(self, world):
        world.ok('apiary', 'login', 'codex', '--hive', 'globex/infra')
        world.ok('apiary', 'use', 'codex', 'globex/infra', '--property',
                 'acme')
        used_by = ('The codex account of ~/src/globex/infra is used by:\n'
                   '  property acme\n'
                   "  Drop property acme's use first: hive apiary logout "
                   'codex --property acme\n')
        assert used_by in world.refused('apiary', 'logout', 'codex',
                                        '--hive', 'globex/infra')
        assert used_by in world.refused('apiary', 'remove',
                                        str(world.hives['globex/infra']))
        shutil.rmtree(world.hives['globex/infra'])
        r = world.run('apiary', 'cleanup', cwd=world.home)
        assert r.returncode == 1 and 'property acme' in r.stdout

    def test_borrowers_are_hives_then_properties_then_the_default(
            self, world):
        world.ok('apiary', 'login', 'claude', '--hive', 'globex/infra')
        world.ok('apiary', 'use', 'claude', 'globex/infra', '--default')
        world.ok('apiary', 'use', 'claude', 'globex/infra', '--property',
                 'acme')
        world.ok('apiary', 'use', 'claude', 'globex/infra', '--hive', 'solo')
        err = world.refused('apiary', 'logout', 'claude', '--hive',
                            'globex/infra')
        assert err.splitlines()[1:4] == ['  ~/src/solo', '  property acme',
                                         '  the apiary default']

    def test_logout(self, world):
        world.ok('apiary', 'login', 'claude', '--property', 'acme')
        world.ok('apiary', 'login', 'claude', '--default')
        out = world.ok('apiary', 'logout', 'claude', '--property', 'acme')
        assert out.startswith('✓ Property acme logged out of claude\n')
        assert out.endswith('  Its hives without one of their own now use '
                            'the apiary default claude account\n')
        assert not (self.property_home(world, 'claude')
                    / 'logged-in').exists()
        assert world.data()['property_accounts'] == {}
        err = world.refused('apiary', 'logout', 'claude', '--property',
                            'acme')
        assert err.startswith('✗ Property acme has no claude account\n')

    def test_logout_of_its_use(self, world):
        world.ok('apiary', 'login', 'codex', '--hive', 'globex/infra')
        world.ok('apiary', 'use', 'codex', 'globex/infra', '--property',
                 'acme')
        out = world.ok('apiary', 'logout', 'codex', '--property', 'acme')
        assert out == ('✓ Property acme no longer uses the codex account of '
                       '~/src/globex/infra\n')

    def test_a_property_no_hive_is_in_any_more_is_listed_and_can_log_out(
            self, world):
        world.ok('apiary', 'login', 'codex', '--property', 'globex')
        assert '✗' not in world.ok('apiary', 'list')   # a hive is in it
        world.ok('apiary', 'remove', str(world.hives['globex/infra']))
        assert rows(world.ok('apiary', 'list'))[-1] == (
            '✗ property globex (no hive is in it; it has codex accounts: '
            'hive apiary logout CLI --property globex)')
        err = world.refused('apiary', 'login', 'claude', '--property', 'x')
        assert 'Properties: acme, globex' in err
        world.ok('apiary', 'logout', 'codex', '--property', 'globex')
        assert world.data()['property_accounts'] == {}
        assert 'globex' not in world.ok('apiary', 'list')

    def test_no_empty_property_accounts_key_is_written(self, world):
        world.ok('apiary', 'login', 'codex', '--hive', 'solo')
        world.ok('apiary', 'login', 'codex', '--default')
        assert 'property_accounts' not in world.data()

    @pytest.mark.parametrize('own', ['login', 'use'])
    def test_a_hive_logout_says_it_now_uses_the_propertys(self, world, own):
        world.ok('apiary', 'login', 'codex', '--property', 'acme')
        world.ok('apiary', 'login', 'codex', '--default')
        if own == 'login':
            world.ok('apiary', 'login', 'codex')
        else:
            world.ok('apiary', 'login', 'codex', '--hive', 'globex/infra')
            world.ok('apiary', 'use', 'codex', 'globex/infra')
        out = world.ok('apiary', 'logout', 'codex')
        assert out.endswith('  It now uses the codex account of property '
                            'acme\n')

    def test_no_account_names_its_property_as_a_way_to_set_one(self, world):
        err = world.refused('claude')
        assert ("Or set its property's:    hive apiary login claude "
                '--property acme\n') in err
        world.write({'hives': [f'~/src/{rel}' for rel in world.hives]})
        shutil.rmtree(world.hives['acme/infra'] / 'repo-1' / '.git')
        assert 'property' not in world.refused('claude')

    def test_dead_login_names_it(self, world):
        world.ok('apiary', 'login', 'claude', '--property', 'acme')
        (self.property_home(world, 'claude') / 'logged-in').unlink()
        err = world.refused('claude')
        assert 'The claude account of property acme is' in err
        assert 'hive apiary login claude --property acme' in err

    def test_a_broken_use_does_not_go_on_to_the_default(self, world):
        world.ok('apiary', 'login', 'claude', '--default')
        world.write({**world.data(), 'property_accounts': {
            'acme': {'claude': {'use': '~/src/globex/infra'}}}})
        err = world.refused('claude')
        assert ('~/src/acme/infra uses the claude account of property acme, '
                'which uses that of ~/src/globex/infra, which has none') in err

    def test_a_hive_using_itself_is_not_taken_for_one_in_two_orgs(
            self, world):
        world.ok('apiary', 'login', 'claude', '--property', 'acme')
        world.write({**world.data(), 'accounts': {
            '~/src/acme/infra': {'claude': {'use': '~/src/acme/infra'}}}})
        err = world.refused('claude')
        assert ('~/src/acme/infra uses the claude account of '
                '~/src/acme/infra, which has none') in err
        assert 'more than one org' not in err
        claude = world.ok('apiary', 'accounts').split('  codex\n')[0]
        assert below(claude, '    ✗ uses ~/src/acme/infra, which has no '
                     'account') == ['infra']

    @staticmethod
    def break_repo(world, how: str) -> None:
        """Make acme/infra's repo-2 one whose org cannot be told."""
        hive_dir = world.hives['acme/infra']
        repo = hive_dir / 'repo-2'
        if how.startswith('origin '):
            world.clone('acme/infra', how.removeprefix('origin '),
                        name='repo-2')
        elif how == 'corrupt config':
            world.clone('acme/infra', 'https://github.com/acme/x',
                        name='repo-2')
            (repo / '.git/config').write_text('[broken\n')
        elif how == 'no HEAD':
            world.clone('acme/infra', 'https://github.com/globex/x',
                        name='repo-2')
            (repo / '.git/HEAD').unlink()
        elif how == 'empty .git in a repo':
            # git run in it would read the hive's own origin, acme's.
            subprocess.run(['git', 'init', '-q', str(hive_dir)], check=True)
            subprocess.run(['git', '-C', str(hive_dir), 'config',
                            'remote.origin.url',
                            'https://github.com/acme/hive'], check=True)
            (repo / '.git').mkdir(parents=True)

    @pytest.mark.parametrize('how', [
        'origin git@[::1]:globex/tools',         # git takes it; no org read
        'origin https://git.example.com/tools',  # at the server's root
        'origin host:/srv/git/tools',            # a directory on the host
        'origin ',                               # an empty URL
        'corrupt config',                        # git cannot read the repo
        'no HEAD',
        'empty .git in a repo',
    ])
    def test_a_repo_whose_org_is_unknown_is_another_org(self, world, how):
        self.break_repo(world, how)
        world.ok('apiary', 'login', 'codex', '--property', 'acme')
        err = world.refused('codex')
        assert ('Its repos are in more than one org, acme, an unknown org'
                in err)
        assert rows(world.ok('apiary', 'list'))[0] == (
            '✓ ~/src/acme/infra  no property: repos in acme, an unknown org')

    def test_every_origin_url_counts(self, world):
        # git fetches from the first, which `config --get` does not give.
        repo = world.hives['acme/infra'] / 'repo-1'
        subprocess.run(['git', '-C', str(repo), 'config', '--add',
                        'remote.origin.url', 'https://github.com/acme/x'],
                       check=True)
        world.ok('apiary', 'login', 'codex', '--property', 'acme')
        assert world.session('codex')['home'] == str(
            self.property_home(world, 'codex'))
        subprocess.run(['git', '-C', str(repo), 'config', '--replace-all',
                        'remote.origin.url', 'https://github.com/globex/x'],
                       check=True)
        subprocess.run(['git', '-C', str(repo), 'config', '--add',
                        'remote.origin.url', 'https://github.com/acme/x'],
                       check=True)
        assert ('Its repos are in more than one org, acme, globex'
                in world.refused('codex'))

    def test_the_unknown_org_is_no_property(self, world):
        self.break_repo(world, 'corrupt config')
        err = world.refused('apiary', 'login', 'codex', '--property', '?')
        assert 'Properties: acme, globex\n' in err
        assert 'property_accounts' not in world.data()

    @pytest.mark.parametrize('origin', ['/srv/git/tools', '../tools',
                                        'file:///srv/git/tools', ''])
    def test_a_repo_with_a_local_origin_or_none_is_in_no_org(self, world,
                                                             origin):
        world.clone('acme/infra', origin or 'x', name='repo-2')
        if not origin:
            subprocess.run(['git', '-C', str(world.hives['acme/infra']
                                             / 'repo-2'),
                            'config', '--unset', 'remote.origin.url'],
                           check=True)
        world.ok('apiary', 'login', 'codex', '--property', 'acme')
        assert world.session('codex')['home'] == str(
            self.property_home(world, 'codex'))

    @pytest.mark.parametrize('origin, shown', [
        ('ssh://git@[::1/acme/solo', 'no property: repos in an unknown org'),
        ('https://u@host:abc/acme/solo', 'property acme'),   # a bad port
    ])
    def test_a_malformed_origin_breaks_no_listing(self, world, origin,
                                                  shown):
        world.clone('solo', origin)
        world.ok('apiary', 'login', 'codex', '--property', 'globex')
        assert f'✓ ~/src/solo  {shown}' in rows(world.ok('apiary', 'list'))
        world.ok('apiary', 'accounts')
        err = world.refused('codex', cwd=world.hives['solo'])
        assert err.startswith('✗ No codex account for ~/src/solo\n')

    def test_a_hive_in_two_orgs_is_in_neither(self, world):
        world.clone('acme/infra', 'https://github.com/globex/tools',
                    name='repo-2')
        assert 'property' not in world.refused('codex')   # nothing to set
        world.ok('apiary', 'login', 'codex', '--default')
        default = str(world.home / '.config/hive/accounts/default/codex')
        assert world.session('codex')['home'] == default
        world.ok('apiary', 'login', 'codex', '--property', 'globex')
        err = world.refused('codex')
        assert 'No codex account for ~/src/acme/infra' in err
        assert 'Its repos are in more than one org, acme, globex' in err
        assert 'hive apiary login codex --hive ~/src/acme/infra' in err
        assert world.session('codex', cwd=world.hives['solo'])[
            'home'] == default
        world.ok('apiary', 'login', 'codex')
        assert world.session('codex')['home'] == str(
            world.account_home('acme/infra', 'codex'))
        out = world.ok('apiary', 'logout', 'codex')
        assert out.endswith('  Its codex launches are refused until it has '
                            'one again: its repos are in more than one org, '
                            'and the property of one has a codex account\n')

    def test_list_shows_each_hives_property(self, world):
        world.clone('acme/infra', 'https://github.com/globex/tools',
                    name='repo-2')
        assert rows(world.ok('apiary', 'list')) == [
            '✓ ~/src/acme/infra  no property: repos in acme, globex',
            '✓ ~/src/globex/infra  property globex',
            '✓ ~/src/solo  property acme',
        ]

    def test_listing_puts_its_hives_under_its_account(self, world):
        world.ok('apiary', 'login', 'codex', '--property', 'acme')
        world.ok('apiary', 'login', 'codex', '--default')
        codex = rows(world.ok('apiary', 'accounts').split('  codex\n')[1])
        assert codex == [
            '✓ logged in using chatgpt (property acme)', 'infra', 'solo',
            '✓ logged in using chatgpt (the apiary default)', 'infra']

    def test_listing_a_hive_in_two_orgs(self, world):
        world.clone('acme/infra', 'https://github.com/globex/tools',
                    name='repo-2')
        world.ok('apiary', 'login', 'codex', '--property', 'acme')
        codex = rows(world.ok('apiary', 'accounts').split('  codex\n')[1])
        assert codex[-3:] == ['none: repos in more than one org',
                              'infra', 'tools']

    def test_move_carries_its_use_along(self, world):
        world.ok('apiary', 'login', 'codex', '--hive', 'globex/infra')
        world.ok('apiary', 'use', 'codex', 'globex/infra', '--property',
                 'acme')
        world.ok('apiary', 'move', 'globex/infra',
                 str(world.home / 'src' / 'globex-2'), cwd=world.home)
        assert world.data()['property_accounts'] == {
            'acme': {'codex': {'use': '~/src/globex-2'}}}

    def test_removing_hives_keeps_it(self, world):
        world.ok('apiary', 'login', 'claude', '--property', 'acme')
        before = world.data()['property_accounts']
        world.ok('apiary', 'remove', str(world.hives['solo']))
        assert world.data()['property_accounts'] == before

    @pytest.mark.parametrize('properties', [
        [],
        {'acme': 'x'},
        {'acme': {'claude': {'token': 'x'}}},
        {'Acme': {'claude': {'home': 'x'}}},
        {'../x': {'claude': {'home': 'x'}}},
    ])
    def test_malformed_property_accounts_are_refused(self, world,
                                                     properties):
        world.write({**world.data(), 'property_accounts': properties})
        assert 'Invalid apiary config' in world.refused('claude')

    @pytest.mark.parametrize('other', [['--hive', 'solo'], ['--default']])
    def test_property_with_another_owner_is_a_usage_error(self, world,
                                                          other):
        r = world.run('apiary', 'login', 'claude', '--property', 'acme',
                      *other)
        assert r.returncode == 2 and 'not allowed with' in r.stderr


def rows(out: str) -> list[str]:
    """The listing's lines, without their indentation."""
    return [line.strip() for line in out.splitlines()]


def below(out: str, heading: str) -> list[str]:
    """The repos listed under an account heading: the indented lines after it."""
    lines = out.splitlines()
    repos = []
    for line in lines[lines.index(heading) + 1:]:
        if not line.startswith(' ' * 8):
            break
        repos.append(line.strip())
    return repos


class TestAccounts:
    def test_lists_repos_by_group_then_cli_then_account(self, world):
        world.write({**world.data(), 'repo_groups': FORGES})
        world.clone('acme/infra', 'https://git.example.com/acme/infra.git')
        world.clone('globex/infra', 'https://github.com/globex/infra')
        world.clone('solo', 'git@github.com:me/solo.git')
        world.ok('apiary', 'login', 'claude', '--hive', 'solo')
        world.ok('apiary', 'use', 'claude', 'solo')
        assert world.ok('apiary', 'accounts').splitlines() == [
            '━━ Forge (home) ━━',
            '  claude',
            '    ✓ owner@example.com, Acme',
            '        infra',
            '  codex',
            '      none',
            '        infra',
            '',
            '━━ GitHub ━━',
            '  claude',
            '    ✓ owner@example.com, Acme',
            '        solo',
            '      none',
            '        infra',
            '  codex',
            '      none',
            '        infra',
            '        solo',
        ]

    def test_without_groups_there_is_no_group_heading(self, world):
        world.clone('solo', 'https://github.com/me/solo')
        assert world.ok('apiary', 'accounts').splitlines() == [
            '  claude',
            '      none',
            '        solo',
            '        ~/src/acme/infra',
            '        ~/src/globex/infra',
            '  codex',
            '      none',
            '        solo',
            '        ~/src/acme/infra',
            '        ~/src/globex/infra',
        ]

    def test_repo_no_group_matches_is_under_other(self, world):
        world.write({**world.data(), 'repo_groups': FORGES})
        world.clone('acme/infra', 'https://github.com/acme/infra')
        world.clone('solo', 'https://elsewhere.example.com/me/solo')
        out = rows(world.ok('apiary', 'accounts'))
        assert [r for r in out if '━━' in r] == ['━━ GitHub ━━', '━━ Other ━━']
        assert out.index('solo') > out.index('━━ Other ━━')
        assert out.index('~/src/globex/infra') > out.index('━━ Other ━━')

    def test_first_matching_group_wins(self, world):
        world.write({**world.data(), 'repo_groups': [
            {'label': 'Acme', 'url_prefix': 'https://github.com/acme/'},
            *FORGES]})
        world.clone('acme/infra', 'https://github.com/acme/infra')
        world.clone('globex/infra', 'https://github.com/globex/infra')
        out = rows(world.ok('apiary', 'accounts'))
        assert [r for r in out if '━━' in r] == [
            '━━ Acme ━━', '━━ GitHub ━━', '━━ Other ━━']

    def test_host_repo_groups_match_https_ssh_and_ssh_aliases(self, world):
        ssh_stub = world.bin / 'ssh'
        ssh_stub.write_text(
            '#!/bin/sh\n'
            'host="$3"\n'
            'case "$host" in\n'
            '  github-acme) echo "hostname github.com" ;;\n'
            '  forge-acme) echo "hostname forge.example.com" ;;\n'
            '  *) echo "hostname $host" ;;\n'
            'esac\n')
        ssh_stub.chmod(0o755)
        world.write({**world.data(), 'repo_groups': [
            {'label': 'Custom Forge', 'host': 'forge.example.com'},
            {'label': 'GitHub', 'host': 'GitHub.COM'},
        ]})
        world.clone('acme/infra', 'ssh://git@forge-acme/acme/infra.git')
        world.clone('globex/infra', 'git@github-acme:globex/site.git')
        world.clone('solo', 'https://github.com/me/solo.git')
        out = world.ok('apiary', 'accounts')
        assert '━━ Custom Forge ━━' in out
        assert '━━ GitHub ━━' in out
        assert '━━ Other ━━' not in out
        assert out.index('infra') < out.index('━━ GitHub ━━')
        assert out.index('site') > out.index('━━ GitHub ━━')
        assert out.index('solo') > out.index('━━ GitHub ━━')

    def test_mixed_url_prefix_and_host_precedence_and_group_filter(self, world):
        world.write({**world.data(), 'repo_groups': [
            {'label': 'Acme GitHub', 'url_prefix': 'https://github.com/acme/'},
            {'label': 'GitHub', 'host': 'github.com'},
        ]})
        world.clone('acme/infra', 'https://github.com/acme/infra.git')
        world.clone('globex/infra', 'https://github.com/globex/site.git')
        out = rows(world.ok('apiary', 'accounts'))
        assert [r for r in out if '━━' in r] == [
            '━━ Acme GitHub ━━', '━━ GitHub ━━', '━━ Other ━━']
        filtered = rows(world.ok('apiary', 'accounts', '--group', 'github'))
        assert [r for r in filtered if '━━' in r] == ['━━ GitHub ━━']
        assert 'site' in filtered and 'infra' not in filtered

    def one_repo_per_group(self, world) -> dict[str, str]:
        """A repo in each of FORGES' groups and one in none: group to repo."""
        world.write({**world.data(), 'repo_groups': FORGES})
        world.clone('acme/infra', 'https://git.example.com/acme/forge-repo')
        world.clone('globex/infra', 'https://github.com/globex/hub-repo')
        world.clone('solo', 'https://elsewhere.example.com/me/other-repo')
        return {'Forge (home)': 'forge-repo', 'GitHub': 'hub-repo',
                'Other': 'other-repo'}

    @pytest.mark.parametrize('names, shown', [
        ('github', ['GitHub']),
        ('GITHUB', ['GitHub']),
        ('Forge (home)', ['Forge (home)']),
        ('forge', ['Forge (home)']),
        ('other', ['Other']),
        # Several, shown in the config's order whatever order they are named.
        ('github,forge', ['Forge (home)', 'GitHub']),
        ('other, github', ['GitHub', 'Other']),
        ('g,github', ['GitHub']),
    ])
    def test_group_option_shows_only_the_groups_it_names(
            self, world, names, shown):
        repos = self.one_repo_per_group(world)
        out = rows(world.ok('apiary', 'accounts', '--group', names))
        assert [r for r in out if '━━' in r] == [f'━━ {g} ━━' for g in shown]
        assert {r for r in out if r in repos.values()} == {
            repos[g] for g in shown}

    def test_group_option_takes_an_equals_sign(self, world):
        self.one_repo_per_group(world)
        out = rows(world.ok('apiary', 'accounts', '--group=github'))
        assert [r for r in out if '━━' in r] == ['━━ GitHub ━━']

    def test_whole_label_is_picked_before_a_longer_one(self, world):
        world.write({**world.data(), 'repo_groups': [
            {'label': 'Git', 'url_prefix': 'https://git.example.com/'},
            {'label': 'GitHub', 'url_prefix': 'https://github.com/'}]})
        world.clone('acme/infra', 'https://git.example.com/acme/infra')
        world.clone('solo', 'https://github.com/me/solo')

        def headings(names: str) -> list[str]:
            out = rows(world.ok('apiary', 'accounts', '--group', names))
            return [r for r in out if '━━' in r]

        assert headings('git') == ['━━ Git ━━']
        assert headings('gi') == ['━━ Git ━━', '━━ GitHub ━━']

    @pytest.mark.parametrize('names, unknown', [
        ('gitlab', 'gitlab'),
        ('hub', 'hub'),            # the start of a label, not any part of it
        ('github,gitlab', 'gitlab'),
        ('github,', ''),
        ('', ''),
    ])
    def test_group_option_refuses_a_name_that_picks_no_group(
            self, world, names, unknown):
        self.one_repo_per_group(world)
        r = world.run('apiary', 'accounts', '--group', names)
        assert r.returncode == 1 and r.stdout == ''
        assert f'No repo group named {unknown!r}' in r.stderr
        assert 'Groups: Forge (home), GitHub, Other' in r.stderr
        assert 'names no repo_groups' not in r.stderr

    def test_group_option_is_checked_before_any_cli_is_asked(self, world):
        self.one_repo_per_group(world)
        world.ok('apiary', 'login', 'claude')
        asked = world.account_home('acme/infra', 'claude') / 'status-asked'
        asked.unlink()   # login asked, to confirm itself
        world.refused('apiary', 'accounts', '--group', 'gitlab')
        assert not asked.exists()
        world.ok('apiary', 'accounts', '--group', 'github')
        assert asked.exists()

    def test_repeated_group_options_add_up(self, world):
        self.one_repo_per_group(world)
        out = rows(world.ok('apiary', 'accounts', '--group', 'github',
                            '--group=other,forge'))
        assert [r for r in out if '━━' in r] == [
            '━━ Forge (home) ━━', '━━ GitHub ━━', '━━ Other ━━']
        assert "No repo group named 'gitlab'" in world.refused(
            'apiary', 'accounts', '--group', 'gitlab', '--group', 'github')

    def test_picked_groups_without_repos(self, world):
        world.write({**world.data(), 'repo_groups': FORGES})
        world.clone('solo', 'https://github.com/me/solo')
        world.clone('acme/infra', 'https://github.com/acme/infra')
        world.clone('globex/infra', 'https://github.com/globex/infra')
        # Said only when nothing is left to show.
        assert world.ok('apiary', 'accounts', '--group', 'forge,other') == (
            'No repos in Forge (home), Other\n')
        assert world.ok('apiary', 'accounts', '--group', 'forge,github') == (
            world.ok('apiary', 'accounts', '--group', 'github'))
        assert 'No repos' not in world.ok('apiary', 'accounts')

    def test_group_option_without_configured_groups(self, world):
        world.clone('solo', 'https://github.com/me/solo')
        assert world.ok('apiary', 'accounts', '--group', 'other') == world.ok(
            'apiary', 'accounts')
        err = world.refused('apiary', 'accounts', '--group', 'github')
        assert 'Groups: Other' in err
        assert '~/.config/hive/apiary.json names no repo_groups' in err

    def test_prefix_matches_only_the_start_of_an_origin(self, world):
        world.write({**world.data(), 'repo_groups': [
            {'label': 'Middle', 'url_prefix': 'github.com/'}, *FORGES]})
        world.clone('solo', 'https://github.com/me/solo')
        out = rows(world.ok('apiary', 'accounts'))
        assert [r for r in out if '━━' in r] == ['━━ GitHub ━━', '━━ Other ━━']

    def test_one_label_is_one_group_over_https_and_ssh(self, world):
        world.write({**world.data(), 'repo_groups': [
            *FORGES,
            {'label': 'Forge (home)',
             'url_prefix': 'ssh://git@git.example.com:2222/'}]})
        world.clone('acme/infra', 'https://git.example.com/acme/infra.git')
        world.clone('solo', 'ssh://git@git.example.com:2222/me/solo.git')
        out = world.ok('apiary', 'accounts')
        assert [r for r in rows(out) if '━━' in r] == [
            '━━ Forge (home) ━━', '━━ Other ━━']
        assert below(out, '      none') == ['infra', 'solo']

    @pytest.mark.parametrize('origin, name', [
        ('https://github.com/me/app.git', 'app'),
        ('https://amy@github.com/me/app.git/', 'app'),
        ('git@github.com:me/app.git', 'app'),
        ('git@github.com:app.git', 'app'),
        ('ssh://git@git.example.com:2222/me/app.git', 'app'),
        ('/srv/git/app/.git', 'app'),
        ('ssh://git:a-password@git.example.com/me/app/.git', 'app'),
        ('https://:a-password@github.com/me/app', 'app'),
        # Nothing to name it by: its hive's path, and never the URL.
        ('ssh://git:a-password@/', '~/src/solo'),
        ('ssh://git:a-password@git.example.com', 'git.example.com'),
    ])
    def test_repo_is_named_by_the_end_of_its_origin(self, world, origin, name):
        world.write({'hives': ['~/src/solo']})
        world.clone('solo', origin)
        out = world.ok('apiary', 'accounts')
        assert below(out, '      none') == [name]
        assert 'a-password' not in out

    def test_clones_under_dot_local_are_not_the_hives_repos(self, world):
        world.clone('solo', 'https://github.com/me/solo')
        world.clone('solo', 'https://github.com/other/borrowed',
                    name='repo-1/.local/borrowed')
        out = world.ok('apiary', 'accounts')
        assert 'borrowed' not in out and 'solo' in rows(out)

    def test_accounts_are_sorted_by_name_then_none(self, world):
        world.login_as('acme/infra', 'zed@example.com')
        world.login_as('solo', 'Amy@example.com')
        out = rows(world.ok('apiary', 'accounts'))
        claude = out[out.index('claude') + 1:out.index('codex')]
        assert [r for r in claude if not r.startswith('~')] == [
            '✓ Amy@example.com', '✓ zed@example.com', 'none']

    def test_logins_without_a_name_come_after_the_accounts(self, world):
        world.login_as('solo', 'zed@example.com')
        world.ok('apiary', 'login', 'claude')
        (world.account_home('acme/infra', 'claude') / 'logged-in').unlink()
        out = rows(world.ok('apiary', 'accounts'))
        claude = out[out.index('claude') + 1:out.index('codex')]
        assert [r for r in claude if not r.startswith('~')] == [
            '✓ zed@example.com', '✗ not logged in (~/src/acme/infra)', 'none']

    def test_repos_on_an_account_are_sorted_by_name(self, world):
        world.clone('acme/infra', 'https://github.com/acme/zebra')
        world.clone('globex/infra', 'https://github.com/globex/Mango')
        world.clone('solo', 'https://github.com/me/apple')
        world.ok('apiary', 'login', 'claude', '--hive', 'solo')
        for hive in ('acme/infra', 'globex/infra'):
            world.ok('apiary', 'use', 'claude', 'solo', '--hive', hive)
        out = world.ok('apiary', 'accounts')
        assert below(out, '    ✓ owner@example.com, Acme') == [
            'apple', 'Mango', 'zebra']

    def test_same_name_in_one_list_is_told_apart_by_hive(self, world):
        world.clone('acme/infra', 'https://github.com/acme/infra')
        world.clone('globex/infra', 'https://github.com/globex/infra')
        world.clone('solo', 'https://github.com/me/solo')
        world.ok('apiary', 'login', 'claude')
        out = world.ok('apiary', 'accounts')
        # Not under claude, where one has an account and the other has none.
        assert below(out, '    ✓ owner@example.com, Acme') == ['infra']
        assert below(out, '      none') == ['infra', 'solo']
        codex = out[out.index('  codex\n'):]
        assert below(codex, '      none') == [
            'infra (~/src/acme/infra)', 'infra (~/src/globex/infra)', 'solo']

    def test_hive_with_two_repos_lists_both(self, world):
        world.clone('solo', 'https://github.com/me/app')
        world.clone('solo', 'https://github.com/me/cms.git', name='cms-1')
        world.clone('solo', 'https://github.com/me/cms', name='cms-2')
        world.ok('apiary', 'login', 'claude', '--hive', 'solo')
        out = world.ok('apiary', 'accounts')
        assert below(out, '    ✓ owner@example.com, Acme') == ['app', 'cms']

    def test_hive_listed_twice_is_listed_once(self, world):
        (world.home / 'alias').symlink_to(world.hives['solo'])
        world.write({'hives': ['~/src/solo', '~/alias']})
        assert rows(world.ok('apiary', 'accounts')) == [
            'claude', 'none', '~/src/solo', 'codex', 'none', '~/src/solo']

    def test_missing_hive_directory_is_still_listed(self, world):
        world.write({'hives': ['~/src/solo', '~/src/gone']})
        assert '~/src/gone' in rows(world.ok('apiary', 'accounts'))

    def test_one_account_logged_in_twice_is_one_account(self, world):
        world.login_as('acme/infra', 'amy@example.com')
        world.login_as('solo', 'amy@example.com')
        out = world.ok('apiary', 'accounts')
        assert below(out, '    ✓ amy@example.com') == [
            '~/src/acme/infra', '~/src/solo']

    def test_organization_is_part_of_the_account(self, world):
        world.login_as('acme/infra', 'amy@example.com')
        world.login_as('solo', 'amy@example.com', org='Acme')
        out = world.ok('apiary', 'accounts')
        assert below(out, '    ✓ amy@example.com') == ['~/src/acme/infra']
        assert below(out, '    ✓ amy@example.com, Acme') == ['~/src/solo']

    def test_login_without_a_name_is_headed_by_its_status(self, world):
        world.ok('apiary', 'login', 'codex', '--hive', 'solo')
        world.ok('apiary', 'use', 'codex', 'solo')
        out = world.ok('apiary', 'accounts')
        assert below(out, '    ✓ logged in using chatgpt') == [
            '~/src/acme/infra', '~/src/solo']

    def test_logins_without_a_name_are_not_one_account(self, world):
        world.ok('apiary', 'login', 'codex', '--hive', 'solo')
        world.ok('apiary', 'login', 'codex')
        world.ok('apiary', 'use', 'codex', 'solo', '--hive', 'globex/infra')
        out = world.ok('apiary', 'accounts')
        assert below(
            out, '    ✓ logged in using chatgpt (~/src/acme/infra)') == [
                '~/src/acme/infra']
        assert below(out, '    ✓ logged in using chatgpt (~/src/solo)') == [
            '~/src/globex/infra', '~/src/solo']

    def test_nor_are_they_when_their_repos_are_in_two_groups(self, world):
        world.write({**world.data(), 'repo_groups': FORGES})
        world.clone('acme/infra', 'https://git.example.com/acme/infra')
        world.clone('solo', 'https://github.com/me/solo')
        world.ok('apiary', 'login', 'codex', '--hive', 'solo')
        world.ok('apiary', 'use', 'codex', 'solo')
        shared = world.ok('apiary', 'accounts')
        assert below(shared, '    ✓ logged in using chatgpt') == ['infra']
        # One heading under two groups is one login. Two logins say whose.
        world.ok('apiary', 'logout', 'codex')
        world.ok('apiary', 'login', 'codex')
        apart = world.ok('apiary', 'accounts')
        assert below(
            apart, '    ✓ logged in using chatgpt (~/src/acme/infra)') == [
                'infra']
        assert below(apart, '    ✓ logged in using chatgpt (~/src/solo)') == [
            'solo']
        # A group reads the same when it is the only one shown.
        alone = world.ok('apiary', 'accounts', '--group', 'github')
        assert alone == apart.split('\n\n')[1] + '\n'

    def test_claude_login_without_an_email_has_no_name(self, world):
        for hive in ('acme/infra', 'solo'):
            world.ok('apiary', 'login', 'claude', '--hive', hive,
                     FAKE_WHO=json.dumps({'orgName': 'Acme'}))
        out = world.ok('apiary', 'accounts')
        assert below(out, '    ✓ Acme (~/src/acme/infra)') == [
            '~/src/acme/infra']
        assert below(out, '    ✓ Acme (~/src/solo)') == ['~/src/solo']

    def test_dead_login_names_the_hive_that_holds_it(self, world):
        world.ok('apiary', 'login', 'codex', '--hive', 'solo')
        world.ok('apiary', 'use', 'codex', 'solo')
        (world.account_home('solo', 'codex') / 'logged-in').unlink()
        out = world.ok('apiary', 'accounts')
        assert below(out, '    ✗ not logged in (~/src/solo)') == [
            '~/src/acme/infra', '~/src/solo']

    def test_use_of_a_hive_without_an_account(self, world):
        world.write({**world.data(), 'accounts': {
            '~/src/acme/infra': {'claude': {'use': '~/src/solo'}}}})
        out = world.ok('apiary', 'accounts')
        assert below(
            out, '    ✗ uses ~/src/solo, which has no account') == [
                '~/src/acme/infra']

    def test_unknown_is_not_a_verdict(self, world):
        world.ok('apiary', 'login', 'claude')
        out = world.ok('apiary', 'accounts', FAKE_STATUS='garbage')
        assert '    ? status unreadable (exit 0) (~/src/acme/infra)\n' in out

    @pytest.mark.parametrize('settings', [
        {'env': {'ANTHROPIC_BASE_URL': 'secret-value'}}, []])
    def test_overriding_settings_show(self, world, settings):
        (world.home / '.claude').mkdir()
        world.ok('apiary', 'login', 'claude')
        (world.home / '.claude' / 'settings.json').write_text('{}')
        world.session('claude')
        (world.home / '.claude' / 'settings.json').write_text(
            json.dumps(settings))
        out = world.ok('apiary', 'accounts')
        (refused,) = [r for r in rows(out) if r.startswith('✗ ')]
        assert 'env.ANTHROPIC_BASE_URL' in refused or 'Cannot read' in refused
        assert refused.endswith(' (~/src/acme/infra)')   # where to fix it
        assert 'secret-value' not in out

    @pytest.mark.parametrize('status, shown', [
        ('Logged in using ChatGPT', 'logged in using chatgpt'),
        # codex-cli 0.172.0, then wording it does not use today
        ('API key configured - part-of-key\nAuthentication is checked when '
         'you send a request.', 'api key configured'),
        ('Using key part-of-key', 'logged in'),
        ('', None),
    ])
    def test_codex_status_shows_no_part_of_a_key(self, world, status, shown):
        world.ok('apiary', 'login', 'codex')
        out = world.ok('apiary', 'accounts', FAKE_STATUS=status)
        assert f'    ✓ {shown or "logged in using chatgpt"}\n' in out
        assert 'part-of-key' not in out

    def test_progress_shows_on_a_terminal_while_it_loads(self, world):
        world.ok('apiary', 'login', 'claude')
        terminal, stderr = pty.openpty()
        shown = b''
        try:
            child = subprocess.Popen(
                [sys.executable, str(HIVE), 'apiary', 'accounts'],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=stderr, text=True, cwd=world.hives['solo'],
                env={'HOME': str(world.home),
                     'PATH': f'{world.bin}:/usr/bin:/bin'})
            # Read while it runs: a terminal nobody reads fills up, and the
            # spinner then blocks in its write.
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                exited = child.poll() is not None
                while select.select([terminal], [], [], 0.05)[0]:
                    shown += os.read(terminal, 65536)
                if exited:
                    break
            child.kill()   # only a run that outlasted the deadline is alive
            stdout = child.communicate()[0]
        finally:
            os.close(terminal)
            os.close(stderr)
        assert child.returncode == 0
        assert 'Checking accounts...' in shown.decode()
        assert shown.endswith(b'\r\033[K')   # and it clears its own line
        assert 'Checking' not in stdout

    def test_no_progress_when_not_on_a_terminal(self, world):
        world.ok('apiary', 'login', 'claude')
        assert world.run('apiary', 'accounts').stderr == ''


class TestAccountStatus:
    def test_hung_cli_is_unknown(self, tmp_path, monkeypatch):
        def hang(*args, **kwargs):
            raise subprocess.TimeoutExpired('claude', 1)
        monkeypatch.setattr(hive.subprocess, 'run', hang)
        state, detail, named = hive._account_status(
            hive._AGENT_CLIS['claude'], tmp_path)
        assert state is None and 'timed out' in detail and not named
