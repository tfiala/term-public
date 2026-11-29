"""Tests for hive's per-hive claude/codex accounts and launchers.

hive.py runs as a subprocess with its own HOME and fake `claude` and `codex`
executables, so argv, environment and exec are the real ones.
"""
from __future__ import annotations

import json
import os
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
    if os.environ.get('FAKE_STATUS'):
        print(os.environ['FAKE_STATUS'])
        sys.exit(int(os.environ.get('FAKE_STATUS_EXIT', '0')))
    if name == 'claude':
        print(json.dumps({{'loggedIn': mark.exists(), 'authMethod': 'claude.ai',
                          'email': 'owner@example.com', 'orgName': 'Acme'}}))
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


class TestAccounts:
    def test_lists_every_hive(self, world):
        world.ok('apiary', 'login', 'claude', '--hive', 'solo')
        world.ok('apiary', 'use', 'claude', 'solo')
        lines = world.ok('apiary', 'accounts').splitlines()
        assert [' '.join(line.split()) for line in lines] == [
            '~/src/acme/infra', '✓ claude uses ~/src/solo: owner@example.com, Acme', 'codex none',
            '~/src/globex/infra', 'claude none', 'codex none',
            '~/src/solo', '✓ claude owner@example.com, Acme', 'codex none']

    def test_dead_login(self, world):
        world.ok('apiary', 'login', 'codex')
        (world.account_home('acme/infra', 'codex') / 'logged-in').unlink()
        assert '✗ codex   not logged in' in world.ok('apiary', 'accounts')

    def test_borrower_of_a_dead_login(self, world):
        world.ok('apiary', 'login', 'codex', '--hive', 'solo')
        world.ok('apiary', 'use', 'codex', 'solo')
        (world.account_home('solo', 'codex') / 'logged-in').unlink()
        out = world.ok('apiary', 'accounts')
        assert '✗ codex   uses ~/src/solo: not logged in' in out

    def test_unknown_is_not_a_verdict(self, world):
        world.ok('apiary', 'login', 'claude')
        out = world.ok('apiary', 'accounts', FAKE_STATUS='garbage')
        assert '? claude  status unreadable' in out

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
        assert '✗ claude' in out and 'secret-value' not in out
        assert 'env.ANTHROPIC_BASE_URL' in out or 'Cannot read' in out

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
        assert f'✓ codex   {shown or "logged in using chatgpt"}\n' in out
        assert 'part-of-key' not in out


class TestAccountStatus:
    def test_hung_cli_is_unknown(self, tmp_path, monkeypatch):
        def hang(*args, **kwargs):
            raise subprocess.TimeoutExpired('claude', 1)
        monkeypatch.setattr(hive.subprocess, 'run', hang)
        state, detail = hive._account_status(
            hive._AGENT_CLIS['claude'], tmp_path)
        assert state is None and 'timed out' in detail
