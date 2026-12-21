# term-public

Public terminal baseline for macOS, and for the Linux hosts (RHEL 9 family,
Ubuntu) you reach from it over SSH, with:

- Ghostty (macOS; Linux hosts are its SSH targets)
- `bash` 5.x + Starship prompt + `bash-completion` 2.x (Homebrew bash on
  macOS, the system bash on Linux)
- LazyVim, NvChad, and AstroNvim config checkouts with short launcher aliases
- a `hive` workflow for multi-checkout hives and `tmux`-backed dev sessions

## Scope

This repo is intentionally narrower than a personal dotfiles repo. It keeps:

- terminal and shell baseline
- `hive` / `apiary` / `tmux` workflow
- a small bootstrap flow

It avoids:

- personal tokens and machine-local secrets
- vendor- or employer-specific paths
- language runtime clutter

## Layout

- `ghostty/` terminal config and theme
- `bash/` shell config (`bash_profile`, `bashrc`, `inputrc`)
- `starship/` prompt config
- `tmux/` base tmux config (carries the Claude-CLI-safe settings)
- `neovim/configs.bash` Neovim config sources, app names, and aliases
- `scripts/hive.py` hive/apiary/tmux entrypoint
- `setup.sh` config linker and Neovim config installer
- `setup/bootstrap-macos.sh` package/bootstrap helper (macOS)
- `setup/bootstrap-linux.sh` package/bootstrap helper (RHEL 9 family, Ubuntu)
- `setup/term-public-ssh-agent.service` per-user agent for Linux releases that ship
  no socket-activated one of their own
- `ghostty/xterm-ghostty.terminfo` vendored terminfo source, compiled by
  `setup.sh` on hosts without the Ghostty app bundle
- `tests/smoke/bootstrap-linux.sh` post-bootstrap check for a Linux host
- `local/` untracked per-machine overlay created by `setup.sh`
- `docs/decisions/` architecture decision records ([index](docs/decisions/README.md))

## Shell: bash + Starship

The interactive shell is Homebrew **bash 5.x** (issue #15). Anthropic and
OpenAI coding agents repeatedly tripped over zsh-isms — unmatched globs
aborting commands, history-style modifiers mangling `"$var:latest"`-shaped
expansions — so the baseline runs the bash they keep assuming. The
zsh + oh-my-zsh + powerlevel10k stack was removed with it; the prompt
chrome (hive badge, git status, PR number) now comes from
[Starship](https://starship.rs), configured in `starship/starship.toml`.

macOS ships bash 3.2 (2007, GPLv2 freeze) at `/bin/bash`, which is not
acceptable as a daily shell — `setup/bootstrap-macos.sh` installs Homebrew
bash, registers it in `/etc/shells`, and `chsh`es the login shell to it.
`tmux/tmux.conf` also pins `default-shell` to Homebrew bash so hive tmux
sessions run it even before (or without) the `chsh`. Linux already ships
bash 5.x as `/usr/bin/bash`; there `setup/bootstrap-linux.sh` leaves the
system shell alone and `tmux.conf` pins that path instead (see
[Linux hosts](#linux-hosts-rhel-ubuntu)).

vi editing mode with `jk` to escape is set in `bash/bashrc` (bash only);
`bash/inputrc` keeps only mild readline defaults so other readline programs
are unaffected. Ghost-text autosuggestions (ble.sh) were considered and left
out for now; the recall bindings below cover that role.

History matches the zsh-era behavior (which came from oh-my-zsh's
`lib/history.zsh`): entries are timestamped, duplicates and space-prefixed
commands stay out, history expansions (`!!`, `!$`) are loaded for review
instead of run blind, and — the bash spelling of zsh's `share_history` —
every command is flushed to the history file as it runs and the merged
file is reloaded at each prompt, so tmux panes share one live history and
a killed pane loses nothing. `scripts/import-zsh-history.py` does a
one-shot import of an existing `~/.zsh_history` into bash's timestamped
format (`setup.sh` reminds you while one is present).

The history file is `~/.local/state/bash/history`, not bash's default
`~/.bash_history`. A bash started without this config (`bash --norc -i`)
rewrites `~/.bash_history` on exit with bash's defaults: the last 500
lines, timestamps stripped. With the history kept elsewhere, such a shell
can only rewrite a file nothing reads. The first shell after the switch
copies `~/.bash_history` in. If it cannot, it says so and stays on
`~/.bash_history`, and the next shell tries again. A `HISTFILE` you set or
unset yourself is left alone. Shells started before the switch keep
writing the old file until they are restarted (`exec bash`), and their
commands from that window stay only there. Once no such shell remains,
copy out anything you want from that window, and `~/.bash_history` can be
deleted.

Recall — the role zsh-autosuggestions played in the zsh era — comes from
two bindings in `bash/bashrc`. Up/Down prefix-search the history: with
`claude ` typed, Up cycles through only the history lines that start with
`claude `. And [fzf](https://github.com/junegunn/fzf)'s keybindings add
Ctrl-R (fuzzy full-history search — match any fragments in any order),
Ctrl-T (fuzzy-insert a file path), and Alt-C (fuzzy cd). Alt-C works
because `ghostty/config` sets `macos-option-as-alt`; fzf itself is
installed by `setup/bootstrap-macos.sh`.

Preview the shell without installing anything:

```bash
scripts/start-shell-preview.sh            # in the current terminal
scripts/start-shell-preview.sh --ghostty  # in a fresh Ghostty window
```

## Install

1. Install the dependencies for your OS:
   - **macOS:** run `setup/bootstrap-macos.sh` to install baseline
     dependencies and switch the login shell to Homebrew bash (prompts for
     your password for `/etc/shells` and `chsh`).
   - **RHEL 9 family / Ubuntu:** run `setup/bootstrap-linux.sh` (add
     `--dry-run` first to see the plan). Details under
     [Linux hosts](#linux-hosts-rhel-ubuntu).
2. Run `./setup.sh` from the repo root to link config files into place and
   clone any missing Neovim configs into `$XDG_CONFIG_HOME` (default
   `~/.config`).
   Existing Neovim config directories are never updated or replaced.
   It also unlinks zsh-era symlinks (`~/.zshrc`, `~/.zshenv`,
   `~/.p10k.zsh`) left by earlier versions of this repo — only when the
   link target is verifiably a term-public checkout — restoring `.bak`
   backups where they exist, and prints migration guidance for any
   remaining zsh config (bash does not read it). When those installed links
   point to another checkout of this repository, it first carries customized
   machine-local overlay files into this checkout. Existing customizations in
   the new checkout are never overwritten; conflicts are reported with both
   file paths for manual reconciliation. A conflict exits with status 3 before
   any installed links are replaced, so interactive and unattended callers
   both detect the incomplete switch.
3. Restart Ghostty and open a new shell.

## Neovim configs

`setup.sh` installs three independent public config repositories. The shell
aliases select them through Neovim's `NVIM_APPNAME`; they are available when
`nvim` is on `PATH` (or installed as `~/apps/nvim.appimage`).

| Alias | `NVIM_APPNAME` | Source | Branch |
|---|---|---|---|
| `vl` | `nvim-lazyvim` | [`tfiala/nvim-config`](https://github.com/tfiala/nvim-config) | `tfiala` |
| `vn` | `nvim-nvchad` | [`tfiala/nvim-nvchad`](https://github.com/tfiala/nvim-nvchad) | `tfiala` |
| `va` | `nvim-astro5` | [`tfiala/nvim-astro5`](https://github.com/tfiala/nvim-astro5) | `tfiala` |

The repositories are cloned from their personalized `tfiala` configuration
branch with shallow history (their default `main` branches are upstream
starter baselines, not these installed configs).
After installation, each directory is an ordinary working tree: setup leaves
its branch, remotes, local changes, and lockfiles alone on every later run.
`v` continues to launch the default `nvim`, and `vv` presents every `nvim-*`
directory under the XDG config home as a numbered selector.

## Linux hosts (RHEL, Ubuntu)

A Linux host gets the same shell stack as the Mac — bash 5 + Starship, tmux
with the hive config, fzf/ripgrep/fd/bat/eza/gh/jq — and is treated as the
SSH target of a Ghostty window rather than a Ghostty host. Supported: the
RHEL 9 family (RHEL, Rocky, AlmaLinux, CentOS Stream; Fedora takes the same
`dnf` path) and Ubuntu/Debian.

```bash
setup/bootstrap-linux.sh --dry-run   # print the plan: every privileged/network command, nothing changed
setup/bootstrap-linux.sh             # install (sudo, or run as root; without either see below)
./setup.sh                           # link config, install the xterm-ghostty terminfo
tests/smoke/bootstrap-linux.sh       # optional: prove it took
```

What the bootstrap does, and the order it does it in:

- **Package manager first, upstream release second — per tool.** Each tool
  is skipped if already complete, then requested from `dnf`/`apt` one
  package per call, and only if that fails — or reports success while the
  tool is still incomplete — is it installed from the project's own GitHub
  release (starship, ripgrep, fd, bat, eza, gh, jq, fzf have one; tmux,
  git, bash-completion, python3 do not and are reported instead). Release
  binaries go to `/usr/local/bin` (`--bin-dir` overrides), are fetched over
  HTTPS, and are checked against the project's per-asset `.sha256` where
  one is published. Nothing is piped from `curl` into a shell. fzf is two
  artifacts, the binary and the shell bindings `bash/bashrc` sources; each
  is checked and repaired on its own, at the installed binary's version, so
  an interrupted run or a hand-installed bare binary is completed on the
  next run rather than skipped as present.
- **Never a distribution upgrade.** The script installs a tool set; it does
  not run `dnf upgrade` or `apt-get upgrade`, and a failed package-index
  refresh is a warning, not a stop. On Ubuntu the `needrestart` post-install
  scan is suspended for these installs (nothing here is a service), so the
  one-package-per-call loop does not print its report seven times. A RHEL host whose subscription has
  lapsed still gets everything EPEL and its enabled repos provide (fzf,
  ripgrep, fd, bat, gh live in EPEL, which the script enables when
  missing), and the upstream fallback covers the rest — on RHEL 9 that is
  starship and eza, which no enabled repo carries. One unreachable repo or
  missing package never aborts the run; the summary lists anything it could
  not install and exits non-zero in that case.
- **Without root or sudo** the package-manager steps are skipped, the
  upstream releases go to `~/bin` (first on PATH via `bash/bashrc`), and the
  tools that only a package can provide are reported. Enough for a working
  prompt on a box you do not administer.
- **`--dry-run`** prints each privileged command and, for every upstream
  fallback, the concrete download, verification and install commands it
  would run, with `<latest>` standing in for a release version that is
  resolved over the network at run time.
- **Login shell.** Linux already ships bash 5.x, so nothing is installed
  or registered in `/etc/shells`; `chsh -s /bin/bash` runs only when the
  account's login shell is something else (it prompts for your password).
- **Ghostty is not installed.** `setup.sh` compiles the vendored
  `ghostty/xterm-ghostty.terminfo` into `~/.terminfo`, so an SSH session
  from a Ghostty window keeps `TERM=xterm-ghostty` instead of the
  `xterm-256color` fallback in `bash/bashrc`. Regenerate the file after a
  Ghostty upgrade with the command in its header; the test suite compares
  it against the installed bundle on a Mac.

Other differences from the macOS baseline:

- `tmux/tmux.conf` pins `default-shell` to `/usr/bin/bash` on Linux (the
  line is inert on macOS, which has no such path); a hand-built
  `/usr/local/bin/bash` still wins.
- `bash/bashrc` finds `bash-completion` and fzf's key bindings at the RHEL
  (`/usr/share/fzf/shell`), Debian (`/usr/share/doc/fzf/examples`) and
  `~/.fzf/shell` (upstream fallback) locations as well as the Homebrew
  prefixes.
- On Ubuntu the packages install `fdfind` and `batcat`; the bootstrap links
  `~/bin/fd` and `~/bin/bat` to them so the upstream names work.
- `bash/bash_profile` sources `~/.profile` when — and only when — bash
  itself would have read it: no prior `~/.bash_profile` (preserved as
  `.bak`) and no `~/.bash_login`. Ubuntu's stock `~/.profile` is the
  account's login file and puts `~/bin` and `~/.local/bin` on PATH;
  linking `~/.bash_profile` would otherwise shadow it silently.
- `term-theme` is macOS-only (it flips the system appearance). On Linux,
  `hive tmux` reads the mode from `~/.cache/term-theme/mode` if present
  and defaults to night otherwise.
- **ssh-agent.** macOS hands every login session an agent: launchd runs
  `com.openssh.ssh-agent` and injects `SSH_AUTH_SOCK`. Linux has no
  equivalent for an sshd-spawned shell, and what the distribution provides
  varies by release. Checked against the packages themselves:

  | Release | `openssh-client` | user units shipped | socket path |
  |---|---|---|---|
  | Ubuntu 26.04 | 1:10.2p1 | `ssh-agent.service` + `.socket` | `$XDG_RUNTIME_DIR/openssh_agent` |
  | Debian 13 | 1:10.0p1 | `ssh-agent.service` + `.socket` | `$XDG_RUNTIME_DIR/openssh_agent` |
  | Fedora 41 | 9.9p1 | `ssh-agent.service` + `.socket` | `$XDG_RUNTIME_DIR/ssh-agent.socket` |
  | Ubuntu 24.04 / 22.04 | 1:9.6p1 / 1:8.9p1 | `ssh-agent.service` only | — |
  | Debian 12 | 1:9.2p1 | `ssh-agent.service` only | — |
  | RHEL 9 family | — | none | — |

  **Where a socket unit exists**, its `SSH_AUTH_SOCK` is set in the systemd
  *user manager's* environment, which `sshd`'s children never inherit — so
  the agent is listening and no shell can reach it, and `git fetch` over SSH
  fails with `Permission denied (publickey)` on a passphrase-protected key.
  `bash/bashrc` adopts the socket when the agent behind it answers, above the
  interactive-only cutoff so `ssh host 'git fetch'` gets it too. It probes
  reachability rather than trusting the inode: Debian/Ubuntu and Fedora omit
  `RemoveOnStop=`, whose systemd default is off, so a stopped unit can leave a
  socket node that `[[ -S ]]` accepts and `connect()` refuses. Arch sets
  `RemoveOnStop=yes`. The probe accepts only `ssh-add -l`'s documented live
  statuses (0/1) and has a half-second timeout, so a listening but nonresponsive
  endpoint cannot hang shell startup.

  It never starts an agent — an `ssh-agent` per shell orphans one agent per
  login that no later shell can reach.

  **Where no socket unit is shipped** — Ubuntu 24.04 and older, Debian 12 and
  older, the RHEL 9 family — there is nothing to adopt and the block is a
  no-op. `systemctl --user enable --now ssh-agent.socket` fails there, and
  the `ssh-agent.service` those releases do ship is not a substitute: it has
  no `[Install]` section, and on Debian/Ubuntu it is gated behind
  `ConditionPathExists=/etc/X11/Xsession.options`, so it never starts on a
  headless host. Install the unit this repo ships instead:

  ```bash
  mkdir -p ~/.config/systemd/user
  cp setup/term-public-ssh-agent.service ~/.config/systemd/user/
  systemctl --user daemon-reload
  systemctl --user enable --now term-public-ssh-agent.service
  loginctl enable-linger "$USER"   # optional: keep the agent across logins
  ```

  The repo-specific unit and socket names cannot override or unlink the
  distribution's `ssh-agent.service` / `.socket`. `bash/bashrc` checks both
  vendor paths first, then this fallback's
  `$XDG_RUNTIME_DIR/term-public-ssh-agent/agent.sock`.

  After upgrading to a release that ships the socket unit, enable that unit,
  open a new shell, and load the identities into the now-preferred distribution
  agent before disabling and removing `term-public-ssh-agent.service`.

  Either way the agent starts empty: `ssh-add` once per agent lifetime, or
  set `AddKeysToAgent yes` in `~/.ssh/config`.

CI runs the bootstrap for real on every push: natively on `ubuntu-latest`
and inside an `almalinux:9` container as root, each followed by `setup.sh`
and the smoke test, so both package-manager paths and the upstream fallbacks
are exercised.

## Per-Machine Overlay

`setup.sh` creates an untracked `local/` directory in the repo for machine-specific additions.

- `local/env.local` for environment and PATH changes
- `local/bashrc.local` for aliases, functions, and extra shell setup
- `local/bin/` for private helper scripts
- `ghostty/local.config` for machine-specific Ghostty overrides

Template files in `local/` may be committed as examples using the normal
`<real-file>.template` convention. The real file stays untracked. For example:

- `ghostty/local.config.template` is committed
- `ghostty/local.config` is machine-local and ignored

On a fresh checkout, `setup.sh` copies the committed templates for
`local/env.local` and `local/bashrc.local` into place. If setup replaces links
to another verified term-public checkout, customized files under `local/`
(including private `local/bin/` helpers) and `ghostty/local.config` migrate when
the destination is absent or still matches its template. Template-only source
files are ignored.

Migration discovery is intentionally link-based. If an earlier setup run has
already replaced every link to the prior checkout, `setup.sh` cannot infer that
checkout's location; copy or reconcile its overlay manually before deleting it.

This is the place for things like Node path tweaks, k3s helper scripts, or workstation-only tooling that should not be committed back to the public repo.

### Installers that edit your shell profile

`~/.bash_profile` and `~/.bashrc` are symlinks into this repo, so an installer
that "adds itself to your PATH" writes into the **tracked** file rather than a
private dotfile. Docker Desktop did this on 2026-08-18, prepending an
`export PATH="$PATH:/Users/<user>/.docker/bin"` block to `bash/bash_profile`.

When it happens, move the block into the right overlay file — matching the
per-machine overlay contract above, and always with `$HOME` rather than a
literal home path:

- a plain **PATH or environment export** goes in `local/env.local`
- an installer's **shell-init or function block** (nvm, pyenv, conda, rbenv,
  SDKMAN) goes in `local/bashrc.local`, since it defines shell functions and
  completions rather than environment

Then remove **only** the installer's hunk from the tracked file. Inspect
first — a whole-file restore would also discard any in-flight edits of your
own:

```bash
git diff bash/bash_profile        # or bash/bashrc — see exactly what changed
git restore -p bash/bash_profile  # interactive: discard just the installer hunk
```

`git restore -p` walks the file's hunks and asks about each one. If the
installer's lines share a hunk with an edit you want to keep, use `s` to split
it or `e` to edit the hunk before accepting. A whole-file
`git restore bash/bash_profile` is safe only once `git diff` has shown the
installer block is the sole change.

#### What the guard covers

`tests/test_no_machine_specific_config.py` rejects four shapes in tracked
config: a hardcoded home directory, a known installer marker comment, a
`$HOME`-parameterized version-manager init block, and any unrecognized block
prepended to a linked file (caught because it displaces the file's own first
line). The set of linked files is derived from `setup.sh`'s own link table
rather than restated, so adding a linked file forces the guard to advance.

This table is the single inventory of covered installers: each row has a
committed fixture built from the line the tool actually emits, and the tests
assert this table and the fixture set match exactly in both directions.

Some installers interpolate your home directory **literally** at install time
(shown as `/Users/<user>` below) and some write `$HOME`. That difference decides
whether the hardcoded-home detector fires, so it is part of each fixture's
contract rather than a formatting detail.

| Installer | Emitted shape | Detected as |
|---|---|---|
| `docker desktop` | marker comment + `export PATH="$PATH:/Users/<user>/.docker/bin"` | installer marker, hardcoded home |
| `conda` | `# >>> conda initialize >>>` block naming `/Users/<user>/miniconda3` | installer marker, third-party init, hardcoded home |
| `rustup` | `. "$HOME/.cargo/env"` | third-party init |
| `nvm` | `export NVM_DIR="$HOME/.nvm"` + `nvm.sh` source | third-party init |
| `pyenv` | `export PYENV_ROOT="$HOME/.pyenv"` + `pyenv init` | third-party init |
| `rbenv` | `export RBENV_ROOT="$HOME/.rbenv"` + `rbenv init` | third-party init |
| `sdkman` | `export SDKMAN_DIR="$HOME/.sdkman"` + `sdkman-init.sh` | third-party init |
| `google cloud sdk` | marker comment + `/Users/<user>/google-cloud-sdk/path.bash.inc` source | installer marker, third-party init, hardcoded home |
| `jetbrains toolbox` | `# added by JetBrains Toolbox` + PATH | installer marker |

**Boundary:** that test runs in CI, which is after a push. It blocks
integration, but it cannot stop a literal path from first appearing in a commit
on a public branch. Preventing that would need a local pre-push hook, which
this repo does not currently install.

## Day / night mode

`ghostty/config` uses an appearance-pair theme: `palenight` in dark mode and
`GitHub Light High Contrast` in light mode — a near-white, high-contrast
theme that stays readable under bright ambient light and glare. Ghostty
follows the macOS system appearance and restyles all live windows instantly,
including everything inside tmux sessions.

The Starship palette in `starship/starship.toml` uses only named ANSI
colors (`green`, `bright-black`, ...), never numeric 256-cube or hex
values: each Ghostty theme maps ANSI 0-15 against its own background, so
the prompt adapts to day and night automatically. Keep that constraint
when changing prompt colors — a fixed 256-cube value that looks fine on
one background is the washed-out case on the other.

Switch modes with:

```bash
term-theme          # toggle day <-> night
term-theme day      # high-ambient-light mode (light background)
term-theme night    # low-light mode (dark background)
term-theme status   # print the current mode
```

The script flips the macOS system appearance, so the whole OS follows — in a
bright room that is usually what you want. For automatic switching at
sunset/sunrise, set System Settings → Appearance → Auto. The first run may
prompt for automation access to System Events.

Ghostty restyles everything it draws instantly, but programs that pick their
own colors need help — the appearance-pair theme only remaps the 16 ANSI
colors, not the 256-color cube or truecolor values most TUIs use. `term-theme`
records the mode in `~/.cache/term-theme/mode` and nudges each consumer:

- **bash prompt (Starship)** — needs no nudge: the palette is named ANSI
  colors only, so Ghostty's restyle recolors the prompt instantly, running
  shells included. That constraint is what removed the old p10k mode
  watcher; keep it when changing prompt colors.
- **hive tmux** — `scripts/hive.py` carries per-hive day palettes; sessions
  are styled for the current mode at creation, and `term-theme` restyles
  live sessions via `hive tmux restyle`. Existing shells keep the
  `HIVE_COLOR_*` env they started with until a new pane/window.
- **tmux copy-mode & messages** — needs no nudge, the opposite way from
  Starship: tmux's defaults for the mouse-drag selection (`mode-style`),
  search matches, and the message bar are ANSI named colors, and the day
  theme maps yellow/cyan/magenta/red to dark shades — dark-on-dark, an
  invisible selection. `tmux/tmux.conf` pins those styles in truecolor
  hex, which both themes render identically, so they never flip with the
  mode. Keep that constraint when changing them.
- **Claude Code** — stores its theme in `~/.claude/settings.json` (the
  `/config` preferences moved there in 2.1.119); `term-theme` flips it
  between `light`/`dark`, preserving a daltonized/ansi variant and leaving
  `auto`/custom themes alone — the supported `auto` theme already follows
  the terminal appearance by itself, so on `auto` there is nothing to
  sync. Restart running sessions (or use `/theme`) to repaint.
- **codex** — its accent palette (status line, inline code, links) comes
  from its syntax theme, not the terminal: background detection gets no
  answer inside tmux and falls back to the dark default, whose pastel
  truecolors wash out on the day background. `term-theme` flips
  `tui.theme` in `~/.codex/config.toml` between `catppuccin-latte` (day)
  and `catppuccin-mocha` (night), leaving any other deliberately pinned
  theme alone. Restart codex after a flip.
- **grok** — best handled by grok itself: set `ui.theme = "auto"` in
  `$GROK_HOME/config.toml` (default `~/.grok/config.toml`), or `/theme` →
  *auto (follow system)*. `auto` (alias `system`) reads the same macOS
  appearance this script flips and re-reads it every few seconds, so grok
  repaints live, with no restart and nothing for `term-theme` to write;
  `auto_light_theme`/`auto_dark_theme` already default to the
  GrokDay/GrokNight pair, so there is nothing else to configure. That is
  the recommended setting, but it is opt-in, and until a config takes it
  grok never follows the terminal at all — an unset theme means GrokNight
  forever, and a pin to GrokDay keeps dark-on-white text all night. So
  `term-theme` also flips that pair between `grokday` (day) and
  `groknight` (night), recognizing grok's aliases
  (`grok-day`/`light`/`day`, `grok-night`/`dark`, case-insensitively);
  restart grok (or use `/theme`) to repaint after one of those flips.

  Choosing to flip means resolving what grok will actually render, which
  is not one key in one file. The config root follows `$GROK_HOME`. The
  layers merge lowest to highest — `/etc/grok/managed_config.toml`, then
  the org-deployed `managed_config.toml` in that root, then `config.toml`
  — each replacing the last, and the canonical `ui.theme` is read from the
  merged result. So a managed `auto` or pinned theme is respected rather
  than overwritten, and a config naming only the legacy `ui.ui_theme`
  alias does not displace a managed canonical `ui.theme`. That alias is
  flipped in place only when it is the key actually controlling the result
  and `config.toml` is what carries it; otherwise the canonical key is
  written there, which precedence puts above every lower layer, and the
  managed files are never edited. A bare top-level `theme` key is outside
  the documented schema, so the hook stands down and warns rather than
  guess at it. Left alone as deliberate: `auto`/`system` and any pinned
  theme (`tokyonight`, `rosepine-moon`, `oscura-midnight`). `terminal`
  (aliases `transparent`, `native`) is left alone too, since it draws from
  the terminal's own ANSI palette that Ghostty already remaps — but it is
  rollout-gated: until the rollout reaches your account, or you set
  `GROK_TERMINAL_THEME=1` (or `[features] terminal_theme = true`), the
  name does not parse and grok falls back to its default dark theme, which
  nothing here will flip; prefer `auto` in that case. Anything outranking
  `config.toml` also outranks the flip — `GROK_THEME`/`LC_GROK_THEME`, the
  `GROK_CONFIG`/`GROK_CONFIG_PATH` overlay, and `requirements.toml`/MDM.
- **neovim** — follows the appearance at startup via the nvim config
  (`vim.o.background` resolved from the macOS appearance, tokyonight picks
  its day/night style from it). Restart nvim after a flip.

Flips made outside `term-theme` (System Settings, scheduled Auto) restyle
Ghostty but skip these hooks. Afterwards, run `term-theme day` or
`term-theme night` to match — setting the mode it is already in is
idempotent and runs all the hooks. `term-theme status` only refreshes the
mode file (the non-macOS fallback `hive tmux` reads), not the hive/Claude
hooks.

## Hive tmux

Examples:

```bash
hive status --compact
hive create
hive tmux
hive tmux --hive ~/src/infra
hive tmux --list
hive tmux --new-window
hive tmux role implementer
hive tmux role reviewer
hive tmux role clear
hive tmux pairs
hive tmux kill
hive tmux kill home-dc --yes
```

`hive tmux` starts (or attaches to) a per-hive tmux session — one window per
workspace, a per-hive color theme, compact numeric window tabs, and
backtick-prefix keybindings for the common hive operations. The current tab is
bracketed independent of color, while run-state glyphs remain beside the window
number. The selected branch appears once at right and contracts by task-word
initials as space tightens (`fix/automatic-publication-receipt-ledger` becomes
`fix/aprl`, then `f/aprl`, then `aprl`). The session survives a closed terminal
or a dropped SSH connection. The `tmux/tmux.conf` base config carries the
settings that make Claude CLI render correctly inside tmux (notably
`allow-passthrough on` plus synchronized output) and pins `default-shell` to
Homebrew bash.

Each `hive tmux` run from outside tmux adds a new session (`<hive>-0`,
`<hive>-1`, …) to the hive's tmux session group, and every session in the
group shows the same windows. A window stays open until the last session in
its group is gone, and detaching does not end a session. So
`tmux kill-session -t <hive>-N` ends one view and leaves every window, and the
agents in them, running in the others; the next `hive tmux` shows them all
again.

A session belongs to the hive its `HIVE_ROOT` names, whatever it is called;
the `<hive>-<N>` pattern only names new sessions. So a session renamed with
prefix + `$` stays in its hive: backtick + c still opens a window in it,
`hive tmux` from outside tmux joins its group, and `hive tmux kill` kills it.
`hive tmux --new-window` (what backtick + c runs) only ever adds a window to a
session of its hive. Anywhere else it says why (in the status line too, when
run inside tmux) and exits nonzero, without starting a session.

To really close a hive, use `hive tmux kill [HIVE]` (or
`hive tmux --hive HIVE kill`). It kills every session whose `HIVE_ROOT` is
that hive and nothing else, so `hive tmux kill home` never touches
`home-dc-0`. A session named `<hive>-<N>` with another hive's `HIVE_ROOT`, or
with none (hive always sets it), is left alone and named in the output. It
lists the sessions and the windows it will close, and asks first.
Without a terminal to ask on, it refuses unless given `--yes`, which skips the
question. A window that a session outside the hive also holds stays open, and
the output says so. It can be run from inside one of the hive's own sessions.

Agent windows on the same non-default `(remote, branch)` also get the
ADR-0003 turn indicator: `▶` marks the next prompt, `✓` marks the implementer
window where an approved PR is merged, `?` is reserved for a future
question-aware enricher, and `↩` means the PR is terminal and the checkout can
be put back. Eligibility comes from the pane's process tree, so an ordinary
Node process is never mistaken for Codex. Roles normally come from branch
reflog provenance; use `hive tmux role implementer|reviewer` in a pane when
that provenance is absent, and `hive tmux role clear` to remove the override.
Backtick+`p` opens the pair detail popup. Backtick+`R` clears mutable PR
observations and refreshes immediately while preserving immutable merged
receipts. Turn state is evaluated when a session starts or reloads, when a role
is changed, when a window is selected, and by those two bindings. Selection
refreshes are user-paced and single-flight; turn evaluation is deliberately not
launched from `status-right`, because tmux may restart a completed `#(…)`
command far more often than `status-interval`. Press backtick+`R` after PR
activity when the popup is not already being opened.

Window selection keeps the single-key path for the first ten workspaces:
backtick+`1` through `9` select those window numbers, and backtick+`0` selects
window 10 in a hive session. For any window number, press backtick+`'`, enter
the number, and press Enter. Numbered workspaces are assigned to windows in
numeric suffix order (`wg-2` before `wg-10`).

## Hive forge lookups

`hive pr-check`, `hive issues`, `hive-ci-popup`, the tmux window labels and
the turn indicator look up PRs, issues and CI runs through the forge's CLI
(or Forgejo's HTTP API for `hive-ci-popup`): `gh` or a gh-compatible program
for GitHub remotes and configured forge hosts, and `fj` for any other remote
(Forgejo). A remote's host is resolved through `ssh -G` when reached over SSH
(unless it is already `github.com` or `ssh.github.com`), so SSH host aliases
route by their real `HostName`. `ssh -G` connects nowhere, but it evaluates
your ssh config, `Match exec` commands included, as `gh` itself does for an
alias remote. hive runs it once per SSH host per run, with a one-second limit.
A host it cannot resolve in time counts as itself, so a Forgejo host still
uses `fj`.

Some GitHub owners' repos are visible only to another account, for example
through a wrapper that runs `gh` with its own config. Name that program per
owner (org or user) in the global git config:

```bash
git config --global gh-org.someorg.command ghsomeorg
```

Other git hosts (for example GitHub Enterprise or a self-hosted forge with a
`gh`-compatible CLI adapter) can be configured per resolved host or per
resolved `<host>/<owner>` in the global git config:

```bash
git config --global forge-host.git.example.com.command my-forge-cli
git config --global forge-host.git.example.com/acme.command my-forge-acme
git config --global forge-host.git.example.com.dialect gh   # gh (default) or fj
```

The owner and host match without regard to case, with `<host>/<owner>`
checked before `<host>` (inheriting the host's `dialect` when the owner entry
does not set one). A configured host defaults to the `gh` JSON CLI contract
(`pr list`, `pr view`, `issue list`, `run list`). Each program runs without a
shell or word splitting. A GitHub owner without an entry uses plain `gh`; a
non-GitHub host without a `forge-host` entry uses `fj`. hive reads both
settings the same way as the other local tools that share `gh-org`:

- Only the `command` (and for `forge-host`, `dialect`) entries of the global
  config count, `include`d files included, read once per run. An `includeIf`
  is judged against the directory hive runs from.
- The last entry for an owner or host wins. Values are trimmed, and an empty,
  blank or valueless entry is skipped, so an earlier entry or the fallback
  applies.
- A missing or unreadable global config counts as no entries. A malformed one
  fails lookups (`pr-check`, `tmux pairs`, and `hive-ci-popup` surface git's
  own error text; `hive issues` reports `(query failed)`) instead of silently
  falling back to the wrong CLI. An unsupported `forge-host.<target>.dialect`
  fails the same way.

`hive pr-check` shows a failed lookup as `✗ <branch> (PR lookup failed:
<reason>)`, never as "no PR", and `--clean` leaves that branch alone. On
GitHub, `--head <branch>` also lists PRs from forks' branches of the same name,
so pr-check counts only this repository's PRs. A closed or merged one marks the
branch for `--clean` only when its head commit is the local branch tip;
otherwise it shows as `? <branch> (#N merged at another commit)` and the branch
stays.

## Moving and cleaning up hives

```bash
hive apiary move ~/src/acme/gh/infra ~/src/acme/infra  # keeps its accounts
hive apiary cleanup --dry-run   # which hives are gone from disk; changes nothing
hive apiary cleanup             # take them out of the apiary
```

`hive apiary move` renames the hive's directory and updates `apiary.json` in
one write: its place in the list (and so its tmux color), its claude and codex
account entries, and other hives' use of its accounts. A login home keeps its
directory, so the login stays, and a hive later made at the old path gets a
login home of its own. If the directory was already moved by hand, `move`
updates the apiary and repairs worktrees without moving anything; that is also
how to finish a move whose config write failed. It refuses while the hive has
tmux sessions open. Afterwards it runs `git worktree repair` in each repo,
`.local/` clones included, naming the worktrees that moved with it, so
worktrees inside the hive and outside it keep working. claude keeps session
history and auto memory by the repo's path, so `claude --resume` at the new
path does not list sessions started at the old one.

`hive apiary cleanup` removes the hives whose directories are gone, and their
use of other hives' accounts. Like `remove`, it keeps a hive that holds a login
or lends its account to another hive that stays, a property or the apiary
default, and says how to drop it first
(`hive apiary logout claude --hive ~/src/old`), so that no login is left where
nothing lists it. It exits 1 if it keeps any, under `--dry-run` too.

## Hive accounts

Each hive in the apiary can have its own Claude and Codex account, set
independently, and hives can share one:

```bash
hive apiary login claude                  # log this hive in to its own account
hive apiary login codex --hive acme/infra # or another, by name or path
hive apiary use codex acme/infra          # use that hive's account here
hive apiary accounts                      # every account, and the repos on it
hive apiary logout codex                  # drop it

hive claude --resume                      # start a session on this hive's account
hive codex exec "run the tests"
```

A property is the hives whose repos are all in one forge org, such as every
hive with clones of `github.com/acme/...`. It is named for the org, in lower
case, whatever the forge or host alias: `git@github.com:Acme/infra` and
`github-acme:acme/site` are both in `acme`. `hive apiary list` shows each
hive's property. A property can have an account for each CLI, which its hives
without one of their own use. Give `--property` and the org instead of a hive:

```bash
hive apiary login codex --property acme   # a login of the property's own
hive apiary use claude acme/infra --property acme  # or uses a hive's account
hive apiary logout codex --property acme  # drop it
```

The apiary can also have a default account for each CLI, which every hive
without one of its own or its property's uses. Give `--default` instead:

```bash
hive apiary login claude --default        # a login of the default's own
hive apiary use codex acme/infra --default  # or uses a hive's account
hive apiary logout claude --default       # drop it
```

A hive's own account, or its `use` of another hive's, always wins; then its
property's; then the default. `use` takes only a hive that has an account of
its own, never one that is only on its property's or the default. A hive whose
account a property or the default uses cannot log out, be removed or be cleaned
up until that use is dropped, and `hive apiary move` carries the use along.

A hive whose repos are in more than one org is in no property. It goes on to
the default, unless one of those orgs has a property account: then which one
it should use is unknown, and `hive claude` and `hive codex` refuse to start
until it has an account of its own. Each of a repo's origin URLs counts, if it
has more than one. A repo with no origin, or a local one, counts for no org.
One whose org cannot be told counts as an org of its own that no property has:
an origin names none (such as `host:/srv/git/x`, a repo at a server's root, or
an empty URL), or git cannot read the repo. hive reads an org as
the first part of the origin's path, so a forge served under a sub-path, such
as `https://host/gitea/acme/x`, reads as the org `gitea`; `hive apiary list`
shows which org each hive is in. It also lists a property that holds accounts
but that no hive is in any more, which nothing else would.

`hive apiary accounts` asks each CLI about each login, and lists the accounts
with the repos on them: claude's accounts by name, then codex's, with the hives
that have no account last under `none`, and those refused for being in more
than one org under `none: repos in more than one org`.

```text
━━ Forgejo (home) ━━
  claude
    ✓ amy@example.com
        infra
        site
      none
        tools
  codex
    ✓ logged in using chatgpt
        infra
      none
        site
        tools

━━ GitHub ━━
  claude
  ...
```

A hive is listed by the name of its repo, taken from the origin URL of the
clones in it, or by its own path if it has none. Where two entries of one list
would read the same, each is followed by its hive's path, such as
`infra (~/src/acme/infra)`. Codex gives its logins no name, so two of them are
told apart the same way, and so is any login that is not working: that hive is
the one to log in again.

The groups are yours to name, in `~/.config/hive/apiary.json`. Each entry is a
label plus either `"url_prefix"` (matching the start of an origin URL without
`.git` or an `https` user part) or `"host"` (matching the remote's hostname
case-insensitively after `ssh -G` alias resolution):

```json
"repo_groups": [
  {"label": "Forgejo (home)", "host": "git.example.com"},
  {"label": "GitHub", "host": "github.com"},
  {"label": "Other Forge", "url_prefix": "https://other.example.com/"}
]
```

Groups are shown in this order, and a repo goes to the first one that matches
it. Entries with one label are one group, which is how a forge cloned over both
`https` and `ssh` stays together. Repos that match none are under `Other`, and
so is a hive with no repo. With no `repo_groups` at all there are no group
headings.

`--group` shows only the groups it names, separated by commas or by repeating
the option. A name is a group's label or the start of it, in any case, and
`other` is one too. A name that picks no group is refused, with the groups
there are:

```bash
hive apiary accounts --group github         # GitHub and nothing else
hive apiary accounts --group forgejo,other  # these two, in the config's order
```

`hive claude` and `hive codex` pass every argument on untouched and keep the
current directory. They use the account of the apiary hive that contains it,
so a `.local/` clone counts as part of its hive. Without an account they stop and
print the two commands that set one.

Arguments after `--` go to the CLI's own login command, so codex can be given an
API key or access token, and claude can bill to the Console:

```bash
printenv OPENAI_API_KEY | hive apiary login codex -- --with-api-key
hive apiary login claude -- --console   # still a browser login
```

An account is a login home of its own under `~/.config/hive/accounts/`, selected
with `CLAUDE_CONFIG_DIR` or `CODEX_HOME`, as in `infra/acc`. The CLI logs in to
it and keeps the credential there or in the keychain. hive never reads, stores
or prints one: `apiary.json` records only which home, or which other hive, each
hive uses. Your own login (`~/.claude`, `~/.codex`) is not touched, and plain
`claude` and `codex` still use it.

Variables that would override the home's login (`ANTHROPIC_API_KEY`,
`OPENAI_API_KEY`, provider switches and base URLs) are not passed to the
session, and hive names the ones it dropped. Claude user settings that would do
the same (`apiKeyHelper`, or those variables under `env`) stop the login or
launch; a project's own settings still apply, as in plain claude.
Logging in or out of codex also stops that account's background daemon, which
would otherwise keep the old login.

A CLI reads its user configuration from the same home, so each login and launch
links yours in: `CLAUDE.md`, `settings.json`, `keybindings.json`, skills, agents
and commands for claude, and `AGENTS.md` and skills for codex. Whatever the home
already has is left alone, so an account can keep its own version. Session
history, auto memory, plugins, MCP servers and codex's `config.toml` are per
account.

## Tests

Run:

```bash
pytest
```

GitHub Actions runs the test suite on push and pull request, plus the two
Linux bootstrap jobs described under [Linux hosts](#linux-hosts-rhel-ubuntu).
