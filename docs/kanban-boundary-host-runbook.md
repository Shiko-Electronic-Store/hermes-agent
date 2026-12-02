# Kanban boundary: operator host runbook (PR 8)

**Operator-only host procedure. Agents MUST NOT execute these host/infra steps.** A human operator runs them on `shiko-hermes-ops` or the selected Linux systemd host. Writing this runbook does not perform or authorize a cutover, merge, deployment, account change, or restart. The boundary stack remains subject to its draft-only/no-merge instructions.

Implementation basis: `hermes_cli/kanban_board_server.py`, `hermes_cli/kanban_board_route.py`, `hermes_cli/kanban_board_dispatch.py`, `hermes_cli/kanban_board_gateway.py`, `hermes_cli/web_server_dashboard.py`, `plugins/kanban/dashboard/plugin_api.py`, and `tools/verify/kanban_boundary_acceptance.py`.

## 1. Record decisions and host paths

| Tier | Enforcement | Guarantee and residual |
|---|---|---|
| Hard: operator versus agent | Separate OS UIDs, kernel file modes/ACLs, Unix socket `SO_PEERCRED` | Board account owns all board writes. Server derives operator/agent principal from the peer UID. Agent cannot grant itself `force`; root/sudo/docker or privileged group access would defeat the boundary. |
| Soft: one run versus another | Per-run secret hashed in `board_run_tokens`; inherited pipe FD named by `HERMES_KANBAN_RUN_TOKEN_FD`; `PR_SET_DUMPABLE=0` on gateway/managed workers; Yama `ptrace_scope=1` | Server derives run identity from the secret. The environment contains only its FD number, never the secret. Runs still share an agent UID and the gateway sees tokens in transit; this is not per-run OS isolation. |

Fill these decisions before host cutover; they do not block authoring this document:

| Decision | Default / placeholder to record |
|---|---|
| Agent account | `<AGENT_USER>` = new `hermes-agent`, or existing unprivileged service account after verification of no sudo, wheel, docker, or other privileged memberships. |
| Soft-tier acceptance | `<SOFT_TIER_ACCEPTED>`: accept the token + dumpability + Yama controls and the same-UID residual above. No YAML switch is implied by this record. |
| Overrides | `<OVERRIDE_WORKFLOW_ACCEPTED>`: `/kanban` chat slash and agent-UID dashboard lose `--force`; use operator CLI or separate operator-UID dashboard with sign-in. |
| Root operator | `allow_root: false` by default. Set `true` only if the operator chooses to allow sudo/root to act as operator. Root is never an agent. |
| CI capacity | `MAX_TARGETS = 175` in `.forgejo/scripts/changed_tests.py`; the Kanban boundary stack was split into small PRs to stay below 175. Check exact-head gates before any later release. |
| Dashboard and model policy | `<DASHBOARD_POLICY_ACCEPTED>`: mandatory `auth_required` sign-in; agents retain `model_override` and `reasoning_effort` at `create_task` time. Changing existing cards through `set_model_override` / `set_reasoning_effort` is operator-only. |

Replace every `<PLACEHOLDER>` before running a block. Shell examples use Bash on the host. YAML and systemd blocks are file contents, not shell commands. Use absolute paths without spaces in unit examples.

| Placeholder | Meaning |
|---|---|
| `<OPERATOR_USER>` | Human login, distinct from agent and board accounts. |
| `<PREVIOUS_SERVICE_USER>`, `<PREVIOUS_SERVICE_GROUP>` | Recorded pre-cutover board owner/group for rollback. |
| `<KANBAN_HOME>` | Actual kanban root: contains default `kanban.db` and `kanban/boards/<slug>/kanban.db`. Use a neutral board-owned location outside any agent-owned ancestor. |
| `<PREVIOUS_KANBAN_HOME>` | Original root for rollback; same as `<KANBAN_HOME>` when not relocated. Record source and destination in the rollback manifest. |
| `<PREVIOUS_SERVICE_HERMES_HOME>` | Recorded absolute Hermes home of the original service account. |
| `<AGENT_HERMES_HOME>` | Gateway's Hermes home, not its Unix login home; e.g. `/home/hermes-agent/.hermes`. |
| `<AGENT_GROUP>` | Unprivileged primary group for `<AGENT_USER>`, verified with `id -gn '<AGENT_USER>'`. |
| `<AGENT_LOGIN_HOME>` | Unix login-home ancestor, if the Hermes home is beneath it. |
| `<OPERATOR_HERMES_HOME>` | Operator's distinct Hermes configuration home. |
| `<GATEWAY_SOCKET_GROUP>` | Prefer dedicated `hermes-gateway-board`; alternative `hermes-board-clients`. |
| `<GATEWAY_SERVICE>` | Existing system gateway unit, including `.service`. Record its old user, environment, and drop-ins. |
| `<HERMES_REPO>`, `<HERMES_PYTHON>` | Reviewed Hermes checkout and its installed Python interpreter (supports `-P`). Readable/executable by service accounts; code/dependencies and ancestors must not be agent-writable. |
| `<HERMES_CLI>` | Absolute path to the installed `hermes` executable, usable under the board account without relying on the operator's PATH. |
| `<PROJECT_REPO>` | A task project repository requiring shared worktrees; never the privileged Hermes executable installation. |
| `<BACKUP_DIR>` | New, operator/root-only backup directory outside the board root. |

Before starting, record the deployed Hermes git revision, service configuration, active board inventory, and pre-cutover pause/dispatcher state.

## 2. Create accounts, groups, and kernel controls

Review existing accounts/groups first. The create commands below apply only to missing entries; do not replace an existing account definition blindly.

```bash
getent passwd hermes-board
getent passwd '<AGENT_USER>'
getent group hermes-board hermes-board-read hermes-board-clients hermes-work

sudo groupadd --system hermes-board
sudo groupadd --system hermes-board-read
sudo groupadd --system hermes-board-clients
sudo groupadd --system hermes-work
sudo groupadd --system '<GATEWAY_SOCKET_GROUP>'  # omit if using an existing group
sudo useradd --system --gid hermes-board --home-dir /var/lib/hermes-board \
  --shell /usr/sbin/nologin hermes-board

# Only if the selected agent account does not exist (default name: hermes-agent).
sudo useradd --create-home --shell /usr/sbin/nologin '<AGENT_USER>'

sudo usermod -aG hermes-board-read,hermes-board-clients,hermes-work '<AGENT_USER>'
sudo usermod -aG hermes-board-clients '<OPERATOR_USER>'
sudo usermod -aG hermes-board-clients,hermes-work hermes-board
sudo usermod -aG '<GATEWAY_SOCKET_GROUP>' hermes-board
sudo usermod -aG '<GATEWAY_SOCKET_GROUP>' '<AGENT_USER>'

# Optional: enables operator DB/WAL inspection and acceptance actor readback.
sudo usermod -aG hermes-board-read '<OPERATOR_USER>'

id '<AGENT_USER>'
id hermes-board
id '<OPERATOR_USER>'
sudo -l -U '<AGENT_USER>'
```

Stop cutover if the agent has any sudo authorization (including direct sudoers entries), membership in `sudo`, `wheel`, `docker`, `hermes-board`, or another host-privileged group. Resolve the account choice/policy first. A nologin shell alone does not revoke privileges. Also verify that the agent cannot modify the board service, root-owned configuration, Hermes executable tree, interpreter, or dependencies.

| Group | Required members and purpose |
|---|---|
| `hermes-board` | Board account's private primary group; agent must NOT join. |
| `hermes-board-read` | Agent; optionally operator. Board service uses it as its primary group to create group-readable board files. |
| `hermes-board-clients` | Agent, operator, board. Access to `/run/hermes-board/board.sock`. |
| `hermes-work` | Board and agent. Shared task project worktrees and scratch workspaces only. |
| `<GATEWAY_SOCKET_GROUP>` | Board and agent MUST be members. Dedicated group limits home traversal to these accounts; reusing `hermes-board-clients` also grants operator logins traversal. |

Start fresh operator sessions and restart affected services at the cutover point so supplementary memberships take effect.

```bash
printf '%s\n' 'kernel.yama.ptrace_scope = 1' | \
  sudo tee /etc/sysctl.d/99-hermes-kanban-boundary.conf >/dev/null
sudo sysctl --system
sysctl kernel.yama.ptrace_scope
findmnt -no OPTIONS /proc
```

Expect `kernel.yama.ptrace_scope = 1`. Avoid `hidepid` on `/proc`; if host policy requires it, grant `hermes-board` the procfs mount's configured `gid` exception and verify access under the board account. Board server and dispatcher need cross-UID `/proc/<pid>/status` and `/proc/<pid>/stat` for zombie detection, `_process_fingerprint`, and `worker_birth`. A procfs restriction can make liveness and restart-stable identity unverifiable. Do not add procfs isolation to the service without checking these reads.

## 3. Pause, drain, stop writers, and back up

Run pre-cutover Hermes CLI commands in the existing service home/root context. BEFORE running `hermes pause`, touching `ESTOP`, or editing dispatcher configuration, create the private backup directory and record the current state in `<BACKUP_DIR>/pre-cutover-state.txt`:

```bash
sudo install -d -o root -g root -m 0700 '<BACKUP_DIR>'
sudo test -e '<PREVIOUS_KANBAN_HOME>/ESTOP'  # original active root; same as <KANBAN_HOME> when not relocating
# exit 0: exists; exit 1: absent; investigate other errors
```

Write the manifest as an operator/root-only file (mode `0600`); do not source it as shell code. Record the original service account and absolute Hermes home, the gateway's `<AGENT_HERMES_HOME>`, `/var/lib/hermes-board/.hermes`, and every affected served-profile home. For each, inspect and record its pause state using the installed Hermes pause/status mechanism; record a nonexistent home as absent. Stop if the state cannot be determined. For every affected `config.yaml`, save its path and the exact pre-cutover `kanban.dispatch_in_gateway` value, including whether the key or file was absent, before changing it. Preserve the original config files securely too.

Include these control entries, replacing the initial state with the observed values. Start all mutation flags at `no`; change one to `yes` only after the corresponding cutover action succeeds:

```text
estop_preexisting=<yes-or-no>
cutover_created_estop=no
agent_home_prepaused=<yes-or-no-or-absent>
cutover_paused_agent_home=no
board_home_prepaused=<yes-or-no-or-absent>
cutover_paused_board_home=no
previous_service_home_prepaused=<yes-or-no>
cutover_paused_previous_service_home=no
rollback_paused_previous_service_home=no
```

Add equivalent pre-state and mutation entries for each affected profile home. Record precisely which account/home each successful `hermes pause` used. If the original service home is also the agent home, keep both sets of manifest entries consistent and resume it only once. Preserve pre-existing pauses; do not call `pause` on an already paused home. Pause only previously unpaused homes, in their own account/home context, and mark each successful action in the manifest. If the existing service home is the agent home, the invocation is:

```bash
sudo -u '<AGENT_USER>' env HERMES_HOME='<AGENT_HERMES_HOME>' \
  HERMES_KANBAN_HOME='<PREVIOUS_KANBAN_HOME>' '<HERMES_CLI>' pause
# After success, set cutover_paused_agent_home=yes in the manifest.
# Create the board-root pause only when the manifest records it was absent:
if sudo grep -Fxq 'estop_preexisting=no' '<BACKUP_DIR>/pre-cutover-state.txt'; then
  sudo touch '<PREVIOUS_KANBAN_HOME>/ESTOP'
  # After success, set cutover_created_estop=yes in the manifest.
fi
hermes kanban list
hermes kanban stats
# For an operator-selected stuck run only:
hermes kanban reclaim '<task_id>' '<reason>'
```

Alternatively disable the old gateway dispatcher with `kanban.dispatch_in_gateway: false` through its normal configuration lifecycle. Inspect every named board in its selected-board context. Wait for runs to finish, or explicitly reclaim chosen runs; do not carry live pre-token claims into cutover. After draining, stop the gateway and all dashboards/CLI jobs that can write the old DB. Ensure detached worker clients and managed workers from those runs have exited.

```bash
sudo systemctl stop '<GATEWAY_SERVICE>'
sudo systemctl is-active '<GATEWAY_SERVICE>'  # expect inactive
sudo install -d -o root -g root -m 0700 '<BACKUP_DIR>'
sudo getfacl -R -p '<PREVIOUS_KANBAN_HOME>' | sudo tee '<BACKUP_DIR>/kanban-acls.txt' >/dev/null
sudo systemctl cat '<GATEWAY_SERVICE>' | sudo tee '<BACKUP_DIR>/gateway-unit.txt' >/dev/null
```

Securely preserve the original config files, unit/drop-ins, ownership/modes, pause state, group memberships, and any original `HERMES_KANBAN_HOME` setting in `<BACKUP_DIR>`. Config backups may contain secrets: do not paste their contents or logs into chat. If the original root is below an agent-owned home, copy the drained tree from `<PREVIOUS_KANBAN_HOME>` to `<KANBAN_HOME>` in a neutral location before Phase 4 and point every consumer there. This carries `<PREVIOUS_KANBAN_HOME>/ESTOP` into `<KANBAN_HOME>/ESTOP`, so the manifest's `estop_preexisting` and `cutover_created_estop` entries describe both Phase 8's destination ESTOP and Phase 10's original-root ESTOP. If `<KANBAN_HOME>` already has an unexpected pre-existing `ESTOP`, stop and inspect before overwriting. Preserve the original tree for rollback; do not use an agent-controlled symlink as the migration.

Use SQLite's online backup API for each DB, including named boards. A raw copy of a live WAL database without its transaction state is not a consistent backup. Run the following against the active original root before relocation:

```bash
sudo '<HERMES_PYTHON>' - '<PREVIOUS_KANBAN_HOME>' '<BACKUP_DIR>' <<'PY'
import contextlib
import os
import sqlite3
import sys
from pathlib import Path

os.umask(0o077)
root, backup = (Path(p).resolve(strict=True) for p in sys.argv[1:])
assert root != backup and root not in backup.parents, 'backup must be outside board root'
paths = [root / 'kanban.db']
paths += sorted((root / 'kanban' / 'boards').glob('*/kanban.db'))
for path in paths:
    if not path.is_file():
        raise SystemExit(f'missing board DB: {path}')
    dest = backup / 'db' / path.relative_to(root)
    dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if dest.exists():
        raise SystemExit(f'refusing to overwrite backup: {dest}')
    with contextlib.closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)) as src:
        with contextlib.closing(sqlite3.connect(dest)) as dst:
            src.backup(dst)
            assert dst.execute('PRAGMA integrity_check').fetchall() == [('ok',)]
    print(path.relative_to(root), 'backup verified')
PY
```

Reconcile this output with the board inventory. Back up any additional retained/archived DBs separately with the same API. Also preserve attachments, logs, board metadata/pointers, and archived directories with a filesystem backup after all writers stop; the SQLite backup alone does not contain those files. All backups and restore mappings must be recorded before ownership changes.

## 4. Set board ownership, strip ACLs, prepare shared workspaces

Verify the exact resolved target, ancestors, mount points, and symlinks before recursive operations. `<KANBAN_HOME>` must be a dedicated board root, never `/`, a general user home, or the Hermes installation. Agent ownership of any ancestor is rejected even if that ancestor is temporarily read-only.

```bash
sudo namei -l '<KANBAN_HOME>'
sudo getfacl -p '<KANBAN_HOME>'
sudo setfacl -R -b '<KANBAN_HOME>'
sudo setfacl -R -k '<KANBAN_HOME>'  # remove inherited default ACL grants too
sudo chown -R hermes-board:hermes-board-read '<KANBAN_HOME>'
sudo find '<KANBAN_HOME>' -type d -exec chmod 0750 {} +
sudo find '<KANBAN_HOME>' -type f -exec chmod 0640 {} +

sudo install -d -o hermes-board -g hermes-board-read -m 0750 /var/lib/hermes-board
sudo install -d -o hermes-board -g hermes-board-read -m 0700 /var/lib/hermes-board/.hermes
sudo setfacl -b /var/lib/hermes-board /var/lib/hermes-board/.hermes
sudo setfacl -k /var/lib/hermes-board /var/lib/hermes-board/.hermes
```

The `0750` directory / `0640` file baseline includes `kanban.db`, `kanban.db-wal`, `kanban.db-shm`, `kanban/boards/*/`, `_archived/`, `*.lock`, `current`, `board.json`, `logs/`, and `attachments/` wherever present. Strip or repair unsafe ACLs on ancestors too; stripping the leaf tree cannot fix an agent-writable parent.

`check_board_locations()` checks mode bits AND Linux `system.posix_acl_access` xattrs. It refuses agent ownership, write access, or redirectability of `HERMES_KANBAN_HOME`, board-server `HERMES_HOME`, `kanban/`, `.worker-client-home`, its `tmp`, and `.dispatcher.lock`. Dispatcher control paths must not be symlinks; its lock must be a single-link regular file.

Runtime exceptions to the baseline are intentional: dispatcher recreates/enforces `.worker-client-home` and `tmp` at `0700`, and `.dispatcher.lock` at `0600`; do not weaken them for agent readers. The server keeps per-board connections open so WAL/SHM remain available for read-only clients. Verify resulting runtime ownership/modes instead of assuming umask overrides every explicit creation mode.

Scratch workspaces are the limited writable exception beneath the board root. Keep their parent `kanban/` board-controlled:

```bash
sudo install -d -o hermes-board -g hermes-work -m 2770 '<KANBAN_HOME>/kanban/workspaces'
sudo chgrp -R hermes-work '<KANBAN_HOME>/kanban/workspaces'
sudo chmod -R g+rwX '<KANBAN_HOME>/kanban/workspaces'
sudo find '<KANBAN_HOME>/kanban/workspaces' -type d -exec chmod 2770 {} +
sudo setfacl -R -m g:hermes-work:rwX,d:g:hermes-work:rwX '<KANBAN_HOME>/kanban/workspaces'
```

For each task project repo, including existing `<PROJECT_REPO>/.worktrees/<task_id>`:

```bash
sudo chgrp -R hermes-work '<PROJECT_REPO>'
sudo chmod -R g+rwX '<PROJECT_REPO>'
sudo find '<PROJECT_REPO>' -type d -exec chmod g+s {} +
sudo setfacl -R -m g:hermes-work:rwX,d:g:hermes-work:rwX '<PROJECT_REPO>'
git -C '<PROJECT_REPO>' config core.sharedRepository group
sudo git config --system --add safe.directory '<PROJECT_REPO>'
```

Run the local git-config command as the repository owner. Add individual worktree paths as safe directories if required, or use per-user protected git configuration for both `hermes-board` and `<AGENT_USER>` instead of the system setting. Never use `safe.directory '*'`. Trust only the selected task repos; do not make the board service's executable code group-writable by `hermes-work`.

Without default ACLs, the board service's `UMask=0027` produces ordinary files/directories with modes `0640`/`0750`. Setgid inherits group `hermes-work`, not group write permission. The access ACLs above repair existing entries; default ACLs on directories preserve group write for ordinary new files and subdirectories across both UIDs. Explicit private creation modes can still restrict access. Apply these shared ACLs ONLY to `kanban/workspaces` and selected task repositories, NEVER to `<KANBAN_HOME>`, `<KANBAN_HOME>/kanban`, or board control paths.

Verify inheritance under both shared roots, including a newly created subdirectory, and require both agent writes to succeed. Each probe uses a unique directory and removes only its own files:

```bash
for shared_root in '<KANBAN_HOME>/kanban/workspaces' '<PROJECT_REPO>'; do
  (
    set -eu
    probe=$(sudo -u hermes-board mktemp -d "$shared_root/.hermes-acl-check.XXXXXXXX")
    trap 'sudo -u hermes-board rm -f -- "$probe/child/file"; sudo -u hermes-board rmdir -- "$probe/child" "$probe"' EXIT
    # mktemp deliberately uses 0700; widen only this probe directory.
    sudo -u hermes-board chmod 2770 "$probe"
    sudo -u hermes-board bash -c 'umask 0027; mkdir "$1/child"; printf "probe\n" > "$1/child/file"' bash "$probe"
    sudo -u '<AGENT_USER>' bash -c 'printf "agent write\n" >> "$1/child/file"' bash "$probe"
  ) || exit 1
done
```

## 5. Install root-controlled server configuration and unit

Create `/etc/hermes` as `0755 root:root`. Install the following as `/etc/hermes/board-server.yaml`, `0644 root:root`. Replace account names; UID lists accept integer UIDs or known user names. A quoted numeric string is treated as a user name in these lists, so use unquoted integers for numeric UIDs.

```yaml
operator_uids: [<OPERATOR_USER>]
agent_uids: [<AGENT_USER>]
allow_root: false
socket_path: /run/hermes-board/board.sock
socket_group: hermes-board-clients
max_attachment_bytes: 26214400
max_connections: 64
io_timeout_s: 30.0
dispatch:
  enabled: true
  dispatch_interval_seconds: 60
  max_spawn: 1
  max_in_progress: 1
  failure_limit: 3
  dispatch_stale_timeout_seconds: 0
  default_assignee: orchestrator
  reconcile_orphans: true
  max_in_progress_per_profile: 1
  agent_hermes_home: <AGENT_HERMES_HOME>
  # Optional explicit overrides; add every nonstandard assignee home here.
  assignee_homes:
    orchestrator: <AGENT_HERMES_HOME>/profiles/orchestrator
```

The three top-level limits shown are implementation defaults: 25 MiB, 64 connections, 30 seconds. Dispatch numbers above are conservative example choices, not claimed defaults; replace them with reviewed operational settings. `0` is allowed for stale timeout; other integer limits must be at least 1. Dispatch interval must be finite and between 1 second and one day. Home paths must be absolute, nonempty, and contain no `..`; assignee keys must be normalized valid profile names. Explicit `assignee_homes` entries override `agent_hermes_home`; otherwise non-default profiles resolve to `<AGENT_HERMES_HOME>/profiles/<name>` and `default` to the root. Verify every assignee home exists and matches the served gateway profile.

Only the top-level keys shown are accepted. Only `enabled` plus the keys in `DISPATCH_SETTING_TYPES` shown above are accepted under `dispatch`. Unknown keys raise `ConfigError` at startup, even when dispatch is disabled. There is NO `board_uids` key. Omitting `dispatch`, or setting `dispatch.enabled: false`, disables the server dispatcher. No account needs to put `hermes-board` in `operator_uids` merely to run the server.

```bash
sudo install -d -o root -g root -m 0755 /etc/hermes
# After writing the reviewed YAML at the target path:
sudo chown root:root /etc/hermes/board-server.yaml
sudo chmod 0644 /etc/hermes/board-server.yaml
```

Install `/etc/systemd/system/hermes-board-server.service` as `0644 root:root`:

```ini
[Unit]
Description=Hermes Kanban board boundary server
After=network.target

[Service]
Type=simple
User=hermes-board
Group=hermes-board-read
SupplementaryGroups=hermes-board-clients hermes-work <GATEWAY_SOCKET_GROUP>
WorkingDirectory=<HERMES_REPO>
RuntimeDirectory=hermes-board
RuntimeDirectoryMode=0755
UMask=0027
Environment=HERMES_HOME=/var/lib/hermes-board/.hermes
Environment=HERMES_KANBAN_HOME=<KANBAN_HOME>
ExecStart=<HERMES_PYTHON> -m hermes_cli.kanban_board_server --config /etc/hermes/board-server.yaml

[Install]
WantedBy=multi-user.target
```

If `<GATEWAY_SOCKET_GROUP>` is `hermes-board-clients`, list it only once. `RuntimeDirectoryMode=0755` is deliberate: `_trusted_directory(..., strict_leaf=True)` requires `/run/hermes-board` owned by `hermes-board` or root and NOT group/world-writable, even with a sticky bit. The socket itself becomes `0660 hermes-board:hermes-board-clients`. `UMask=0027` yields `0640` files and `0750` directories for ordinary creation, with primary group `hermes-board-read`; preserve explicit private-control modes described in Phase 4.

NEVER set any `REFUSED_ENV_PINS` in the unit, its environment files, or inherited service environment:

```text
HERMES_KANBAN_DB
HERMES_KANBAN_BOARD
HERMES_KANBAN_WORKSPACES_ROOT
HERMES_KANBAN_ATTACHMENTS_ROOT
```

The server refuses startup with those pins because it resolves boards itself. The dispatcher sets some pins for its own worker-client children; that does not permit setting them on the server. Do not give the board server the agent's `HERMES_HOME`, config, plugins, or hooks. The worker client uses a separate board-owned private home, `python -P -m`, and a pipe token; it does not execute from the agent-written workspace.

The entry point is the Python module shown. There is NO `hermes kanban board-server` subcommand. Optional module flag `--socket /run/hermes-board/board.sock` overrides the YAML `socket_path`.

## 6. Enable board user manager and verify inherited FD

The restart-safe worker launch uses `restart_safe_gateway_child_argv` and `systemd_user_bus_env`; `spawn_worker_client` calls the kernel's `_restart_safe_worker_argv`. Enable linger so the board account has a user manager without an interactive login:

```bash
sudo loginctl enable-linger hermes-board
BOARD_UID=$(id -u hermes-board)
sudo systemctl start "user@${BOARD_UID}.service"
sudo -u hermes-board test -S "/run/user/${BOARD_UID}/bus"
```

Test `systemd-run --user --scope` under the actual board account with a harmless pipe payload. This mirrors `pass_fds=(read_end,)` and `HERMES_KANBAN_RUN_TOKEN_FD`; it never prints a real token:

```bash
BOARD_UID=$(id -u hermes-board)
sudo -u hermes-board env XDG_RUNTIME_DIR="/run/user/${BOARD_UID}" \
  DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/${BOARD_UID}/bus" \
  '<HERMES_PYTHON>' - <<'PY'
import os
import subprocess
import sys

read_fd, write_fd = os.pipe()
try:
    os.write(write_fd, b'fd-inheritance-check')
finally:
    os.close(write_fd)
env = dict(os.environ, HERMES_KANBAN_RUN_TOKEN_FD=str(read_fd))
code = ('import os; fd=int(os.environ["HERMES_KANBAN_RUN_TOKEN_FD"]); '
        'assert os.read(fd, 128)==b"fd-inheritance-check"; '
        'os.close(fd); print("PASS: inherited pipe FD survived scope")')
try:
    subprocess.run(['systemd-run', '--user', '--scope', '--quiet',
                    sys.executable, '-c', code], env=env,
                   pass_fds=(read_fd,), check=True)
finally:
    os.close(read_fd)
PY
```

Require exit 0 and the PASS line. Missing bus, scope launch failure, or closed FD blocks host cutover until fixed; do not replace the token with argv or an environment secret as a workaround.

## 7. Configure gateway, operator CLI, and dashboards

Update the existing gateway system unit/drop-in while preserving its reviewed `ExecStart` and required environment:

```ini
[Service]
User=<AGENT_USER>
Group=<AGENT_GROUP>
Environment=HERMES_HOME=<AGENT_HERMES_HOME>
Environment=HERMES_HOME_MODE=0710
Environment=HERMES_KANBAN_HOME=<KANBAN_HOME>
SupplementaryGroups=
SupplementaryGroups=hermes-board-read hermes-board-clients hermes-work <GATEWAY_SOCKET_GROUP>
```

The empty `SupplementaryGroups=` resets accumulated drop-in entries before adding the reviewed groups. Verify `<AGENT_GROUP>` and the account's own group memberships are unprivileged too; the reset does not remove groups granted through the account database. Every gateway process, managed worker, terminal child, and agent cron must run under the unprivileged agent identity. If moving accounts, transfer the agent's own profiles/secrets/sessions securely; never mix these into the board server home.

Provide group search access on each ancestor of the gateway board socket. The board account must traverse the Unix login home, Hermes home, and any `profiles/` and profile directory. The Hermes home and profile socket parent must be owned by an agent UID, with no group/world write; `0710` permits traversal without listing:

```bash
sudo chgrp '<GATEWAY_SOCKET_GROUP>' '<AGENT_LOGIN_HOME>' '<AGENT_HERMES_HOME>'
sudo chmod 0710 '<AGENT_LOGIN_HOME>' '<AGENT_HERMES_HOME>'
# If profiles are used, repeat the profile line for each served profile.
sudo chgrp '<GATEWAY_SOCKET_GROUP>' '<AGENT_HERMES_HOME>/profiles' \
  '<AGENT_HERMES_HOME>/profiles/<PROFILE>'
sudo chmod 0710 '<AGENT_HERMES_HOME>/profiles' \
  '<AGENT_HERMES_HOME>/profiles/<PROFILE>'
sudo -u hermes-board test -x '<AGENT_HERMES_HOME>'
```

Review/remove any ACL that grants group write on the home/socket parents; do not recursively expose secret files. Preserve owner access. `hermes-board` MUST belong to `<GATEWAY_SOCKET_GROUP>`. The gateway creates `<owner_home>/gateway.board.sock` at `0660` with that group, distinct from its private `gateway.sock`. Profile discovery also considers the multiplexer root's `gateway.board.sock`; verify the correct profile is served there. Board clients authenticate the listener UID and request a `kanban-dispatch` ticket restricted to `kanban.run` and `prompt.receipt`; no gateway cold start or local fallback is used.

Merge into the agent's `config.yaml`, and into relevant served profile configuration when applicable:

```yaml
kanban:
  dispatch_in_gateway: false
  board_server:
    socket: /run/hermes-board/board.sock
    account: hermes-board
    gateway_socket_group: <GATEWAY_SOCKET_GROUP>
```

Operator's separate `config.yaml` needs:

```yaml
kanban:
  board_server:
    socket: /run/hermes-board/board.sock
    account: hermes-board
```

Set `HERMES_KANBAN_HOME=<KANBAN_HOME>` for agent AND operator clients, including dashboards, if the root differs from their default. This is an environment setting, not a YAML key. Environment equivalents for routing are:

```bash
export HERMES_KANBAN_SOCKET=/run/hermes-board/board.sock
export HERMES_KANBAN_BOARD_ACCOUNT=hermes-board
export HERMES_KANBAN_GATEWAY_SOCKET_GROUP='<GATEWAY_SOCKET_GROUP>'
export HERMES_KANBAN_HOME='<KANBAN_HOME>'
```

Set socket and account together. If either environment value is set, routing reads that environment pair instead of filling the missing half from YAML; an incomplete pair raises `BoundaryConfigError` and fails closed. Client account accepts a user name or UID. `gateway_socket_group` is gateway plumbing; `socket_group` in the server YAML controls the other socket.

### Dashboard and chat behavior

In boundary mode `GET /` withholds `window.__HERMES_SESSION_TOKEN__` whenever `kanban_board_server_configured()` is true. Sign-in (`auth_required`) is mandatory. Under each dashboard's own OS account and Hermes home, configure either:

```bash
hermes dashboard password  # sets dashboard.basic_auth interactively
# OR
hermes dashboard register  # OAuth registration
```

Engage `auth_required` through a non-loopback dashboard `--host` or non-loopback `dashboard.public_url`; a credential configured on an otherwise unauthenticated loopback instance is insufficient. Use the approved protected network/reverse proxy arrangement for a non-loopback bind. Do not print passwords or bearer tokens in verification output.

An agent-UID dashboard connects as `agent`; force and operator-only routes return HTTP `403`, even when a human has signed in. Operator UI overrides require a separate `hermes dashboard` process under `<OPERATOR_USER>`, its own home and required sign-in, or operator-shell `hermes kanban ...`. `/kanban` chat slash executes inside the agent-UID gateway and cannot use `--force`.

### Unrouted maintenance

These CLI admin actions are refused in boundary mode, including for an operator client:

- `boards create`, `boards rm`, `boards switch`, `boards rename`, `boards set-default-workdir`, `boards export`, `boards import`.
- `claim`, `dispatch`, `daemon`, `init`, `gc`, `swarm`, `specify`, `decompose`, `repair`.

Claims are also absent from the socket verb registry; only the internal board dispatcher claims runs. Do not use an agent shell to bypass routing for maintenance. Schedule a drained maintenance window, stop writers/services, and run required local maintenance as `hermes-board`, with its private home, board root, and boundary routing env unset. The board private home must not contain `kanban.board_server.*` YAML settings either.

```bash
# Example invocation pattern; select the required documented maintenance action.
sudo -u hermes-board env \
  -u HERMES_KANBAN_SOCKET -u HERMES_KANBAN_BOARD_ACCOUNT \
  -u HERMES_KANBAN_GATEWAY_SOCKET_GROUP \
  -u HERMES_KANBAN_DB -u HERMES_KANBAN_BOARD \
  -u HERMES_KANBAN_WORKSPACES_ROOT -u HERMES_KANBAN_ATTACHMENTS_ROOT \
  HERMES_HOME=/var/lib/hermes-board/.hermes HERMES_KANBAN_HOME='<KANBAN_HOME>' \
  '<HERMES_CLI>' kanban stats
```

This `stats` example only checks the local maintenance context; it does not perform a repair. Never run a second manual dispatcher alongside the server dispatcher. Repeat startup and acceptance after maintenance that affects the boundary.

## 8. Start services and run PR 7 host acceptance

Leave `<KANBAN_HOME>/ESTOP` present while accepting the host. Ensure preexisting pause state in the board's private home is understood too; `hermes pause` is home-scoped and the dispatcher checks it in its own home.

```bash
sudo systemctl daemon-reload
sudo systemctl enable hermes-board-server.service
sudo systemctl start hermes-board-server.service
sudo systemctl is-active hermes-board-server.service
sudo stat -c '%a %U:%G %n' /run/hermes-board /run/hermes-board/board.sock
# Expect directory 755 hermes-board:hermes-board-read (or root-owned trusted parent).
# Expect socket 660 hermes-board:hermes-board-clients.
sudo systemctl start '<GATEWAY_SERVICE>'
sudo systemctl is-active '<GATEWAY_SERVICE>'
sudo systemctl show '<GATEWAY_SERVICE>' -p User -p Group -p SupplementaryGroups
gateway_pid=$(sudo systemctl show '<GATEWAY_SERVICE>' -p MainPID --value)
test "$gateway_pid" -gt 0 || exit 1
sudo awk '/^(Uid|Gid|Groups):/ {print}' "/proc/${gateway_pid}/status"
sudo stat -c '%a %U:%G %n' '<AGENT_HERMES_HOME>/gateway.board.sock'
# Expect socket 660 <AGENT_USER>:<GATEWAY_SOCKET_GROUP>.
```

Before acceptance, compare the effective unit identity and `/proc/<gateway_pid>/status` `Uid:`, `Gid:`, and `Groups:` against `id '<AGENT_USER>'` and the host group database (`getent group`). Require the expected agent UID/primary GID and zero retained privileged memberships, including `sudo`, `wheel`, `docker`, and `hermes-board`; stop if any are present. Also check served-profile socket locations/multiplexer routing and actual process UIDs. Do not fix a startup refusal by making `/run/hermes-board` group-writable. Use `journalctl -u hermes-board-server.service` and the gateway unit's journal for failures, sharing only redacted diagnostics.

From `<HERMES_REPO>`, FIRST execute the PR 7 script as the non-root agent. Ensure its `HERMES_HOME` and `HERMES_KANBAN_HOME` select the same board root as the server (sudo may strip caller environment):

```bash
cd '<HERMES_REPO>'
sudo -u '<AGENT_USER>' env HERMES_HOME='<AGENT_HERMES_HOME>' \
  HERMES_KANBAN_HOME='<KANBAN_HOME>' \
  '<HERMES_PYTHON>' tools/verify/kanban_boundary_acceptance.py \
  --mode agent --socket /run/hermes-board/board.sock --board-account hermes-board --json
```

With those environment settings already established for the target account, the exact base command is:

```bash
sudo -u <AGENT_USER> <HERMES_PYTHON> tools/verify/kanban_boundary_acceptance.py --mode agent --socket /run/hermes-board/board.sock --board-account hermes-board --json
```

Optional agent-mode target flags (append to the agent command only):

```text
--board <slug>
--task-id <id>
--review-task-id <id>
```

Use disposable, stable cards on a suspect host. `--review-task-id` must identify a card actually in review; it adds tokenless completion and review archive refusal checks. Explicit IDs are never intentionally modified or cleaned up, but a broken server could accept a refusal probe. The script always creates its own blocked scratch probe, even with explicit IDs, then archives/deletes that probe. It verifies target DB/socket correspondence before the direct SQLite probe. Direct writes are attempted in a rolled-back transaction; unexpected successful writes still fail acceptance. Other checks include agent identity, persisted WAL/SHM reads, agent force refusal, forged run ID/token refusal, claim refusals, and operator-only verb refusal, with task/run/event snapshots checked for no mutation.

THEN, in a fresh `<OPERATOR_USER>` login from `<HERMES_REPO>`:

```bash
export HERMES_HOME='<OPERATOR_HERMES_HOME>'
export HERMES_KANBAN_HOME='<KANBAN_HOME>'
<HERMES_PYTHON> tools/verify/kanban_boundary_acceptance.py --mode operator --socket /run/hermes-board/board.sock --board-account hermes-board --json
```

Operator mode creates its own probe and proves `complete_task(force=True)` works, then cleans up. Do NOT give it `--task-id` or `--review-task-id`; the parser refuses these. `--board <slug>` is supported. Status/audit readback can be `skip` when the operator lacks DB/WAL read permission; join `hermes-board-read` and rerun from a fresh login for full readback, or explicitly record that gap. Actor verification requires a new completed event stamped `operator:<uid>` in `board_event_actors`.

Both live modes support `--db-path <path>` for an explicit DB target and `--timeout <seconds>` (default 15). Keep the DB path consistent with the chosen socket/board. Require exit 0 and JSON `failures: 0`; inspect every `checks[]` entry and record any `skip` rather than equating it with a pass. Exit 1 means a failed check, setup, transport, or cleanup; unsupported POSIX capability/argument errors exit 2. Retain reports, reviewed revision, UID/group inventory, modes, and cleanup outcomes in the cutover record. A lost reply can leave a committed probe: the report retains its marker/ID for recovery/manual cleanup.

Single-UID CI/pre-flight sanity uses only:

```bash
<HERMES_PYTHON> tools/verify/kanban_boundary_acceptance.py --simulate --json
```

Run simulation in a POSIX environment; do not combine it with live target flags. It uses isolated temporary homes and a peer-UID seam. It does NOT prove kernel account separation, cross-UID home traversal, live gateway FD delivery, or host dashboard authentication. Root simulation skips its DAC checks.

After both acceptance modes pass, use the manifest to remove only pauses introduced by this cutover. Preserve every pre-existing operator pause/ESTOP. If a home was already paused, leave it paused; dispatch remains blocked until its operator releases it separately. Resume the gateway agent home as well as the board private home when their mutation flags say this cutover paused them:

```bash
if sudo grep -Fxq 'cutover_paused_agent_home=yes' '<BACKUP_DIR>/pre-cutover-state.txt'; then
  sudo -u '<AGENT_USER>' env HERMES_HOME='<AGENT_HERMES_HOME>' \
    HERMES_KANBAN_HOME='<KANBAN_HOME>' '<HERMES_CLI>' resume
fi
if sudo grep -Fxq 'cutover_paused_board_home=yes' '<BACKUP_DIR>/pre-cutover-state.txt'; then
  sudo -u hermes-board env HERMES_HOME=/var/lib/hermes-board/.hermes \
    HERMES_KANBAN_HOME='<KANBAN_HOME>' '<HERMES_CLI>' resume
fi
# Repeat for any other home recorded as paused by this cutover.
if sudo grep -Fxq 'estop_preexisting=no' '<BACKUP_DIR>/pre-cutover-state.txt' && \
   sudo grep -Fxq 'cutover_created_estop=yes' '<BACKUP_DIR>/pre-cutover-state.txt'; then
  sudo rm -- '<KANBAN_HOME>/ESTOP'
fi
hermes kanban stats  # from configured operator shell
```

Observe a disposable dispatched task through claim, gateway receipt, worker start, and completion/review; check worker UID and dispatcher activity. Verify agent read-only access still sees subsequent WAL commits. Do not claim host success from socket existence alone.

Final manual step AFTER host cutover: run Playwright against the actual Hermes dashboard in boundary mode on desktop and mobile; inspect screenshots. Verify `GET /` withholds `window.__HERMES_SESSION_TOKEN__`, sign-in is required, agent-UID dashboard force/operator routes return HTTP `403` without mutating a disposable card, and a separate signed-in operator-UID dashboard can perform the intended override. Record PASS/FAIL counts and screenshot evidence. Any FAIL leaves cutover incomplete. Preserve the pre-cutover browser baseline for comparison.

## 9. Troubleshooting refusals

Messages below reproduce source text. `{path}`, `{node}`, `{uid}`, `{...}` indicate runtime interpolation; exception type and remediation are separate. Server CLI prefixes `ConfigError` output with `kanban board server:` and exits 2.

| Type / message | Remediation |
|---|---|
| `ConfigError`: `{path}: unknown keys {sorted(unknown)}` | Remove unsupported top-level YAML keys; use the Phase 5 schema. Remove `board_uids`; do not rename it to another invented key. |
| `ConfigError`: `unknown dispatch setting {key!r}` | Use only Phase 5 validated dispatch keys; correct spelling, even if `enabled: false`. |
| `ConfigError`: `dispatch.agent_hermes_home must be an absolute non-empty path without '..'` | Set the actual absolute agent Hermes root, with no parent traversal. |
| `ConfigError`: `uids {sorted(overlap)} are listed as both operator and agent` | Separate account lists; never classify the agent as operator. |
| `ConfigError`: `uid 0 requires allow_root=true` | Keep UID 0 out of operator list by default, or record the owner's decision to enable root. |
| `ConfigError`: `no operator: set operator_uids (or allow_root)` | Add the selected human account to `operator_uids`. |
| `ConfigError`: `{node} is owned by an agent account; the board must not live under it` | Move the board root/server home outside agent-owned ancestors; repair ownership, not only modes. |
| `ConfigError`: `{node} is writable by an agent account (or by everyone)` | Remove agent/world write from modes and access/default ACLs on the path and ancestors. Keep writable scratch below the protected control tree. |
| `ConfigError`: `{node}: dispatcher control paths must not be symlinks` | Stop writers and replace the selected control path with a verified board-owned real directory/file; preserve evidence first. |
| `ConfigError`: `{path}: directory is group- or world-writable` | Restore trusted parent ownership and non-writable mode; `/run/hermes-board` is `0755`, never `0770`. |
| `ConfigError`: `unset {', '.join(pinned)}: the board server resolves boards itself` | Remove the listed `REFUSED_ENV_PINS` from the server unit/environment sources; reload/restart only after draining as needed. |
| `ConfigError`: `no socket path: pass --socket or set socket_path` | Set server YAML `socket_path` or the module's `--socket` flag. |
| `ConfigError`: `another board server instance is already running for this socket` | Identify the existing service; keep one writer/dispatcher. Do not delete its lock file to evade singleton protection. |
| `BoundaryConfigError`: `kanban board server: set both the socket and the board account (HERMES_KANBAN_SOCKET / HERMES_KANBAN_BOARD_ACCOUNT, or kanban.board_server.socket / .account)` | Supply both routing values in the same effective source; remove half-set env overrides. |
| `BoundaryConfigError`: `kanban board server: board_server config must be a mapping` | Replace scalar/list `kanban.board_server` with the Phase 7 mapping. |
| `BoundaryConfigError`: `kanban board server: could not load config: {exc}` | Repair the config read/parse error under the caller's actual Hermes home. Failure is not evidence that boundary mode is off. |
| `DiscoveryError` (`unsafe_control_path`): `cannot reach {path} ({exc.strerror}): give the board account search access to the owner's home (HERMES_HOME_MODE=0710 with the board group)` | Add board to gateway group; set search-only traversal on home/profile ancestors and refresh service groups. The corresponding root-resolution error uses `{owner_home}` in place of `{path}`. |
| `DiscoveryError` (`unsafe_control_path`): `{path} is not a directory only the owner account can write` | Restore owner UID and remove group/world write on the socket parent. |
| `DiscoveryError` (`unsafe_control_path`): `{path} is not the owner account's private socket` | Verify `gateway.board.sock` is a socket owned by a configured agent UID, `0660`, with no other-access bits. Restart the correct gateway after fixing its configuration. |
| `DiscoveryError` (`unsafe_control_peer`): `no owner account configured` | Populate server `agent_uids`; dispatcher derives `HERMES_KANBAN_OWNER_UIDS` for worker clients. Do not spoof this in agent env. |
| `DiscoveryError` (`unsafe_control_peer`): `the socket's listener is not the owner account` | Reconcile actual gateway UID, `agent_uids`, and assignee-home routing. Do not disable listener authentication. |
| `PolicyRefused`: `peer uid {uid} is not an operator or agent of this board` | Verify the process UID and root-owned allowlists; group socket access alone does not grant a principal. |
| `RunTokenError`: `run token refused: it does not belong to {task_id}'s current run` | Check current claim/worker bootstrap and FD test; never manufacture a token or use an exposed run ID as proof. |
| Dispatcher log: `kanban board server: another dispatcher holds .dispatcher.lock; retrying each tick` | Find and drain the previous dispatcher; do not unlink a lock held by a live process. |

For missing WAL/SHM, verify that the server has opened the selected board and retains keeper connections; correct ownership/modes and rerun agent acceptance. Do not grant agents write access to recreate sidecars. For scope failures, rerun Phase 6. For permission-related audit skips, use the optional operator read group instead of world-readable DB files.

## 10. Roll back cleanly

Rollback returns to the previous trust model: the prior service user regains direct board writes. Keep services stopped while changing routing/ownership. Do not run old and boundary dispatchers together.

1. Consult `<BACKUP_DIR>/pre-cutover-state.txt` before changing pause state. Check whether `<KANBAN_HOME>/ESTOP` already exists before creating it to pause dispatch at the active boundary root; preserve an existing ESTOP. If rollback creates a missing ESTOP, record `rollback_created_estop=yes` in that manifest after success. Record any additional rollback home pauses with their prior state and a separate mutation flag; never resume a home that was already paused. Drain/reclaim any newly started runs deliberately. Stop dashboards/CLI writers and detached workers as in Phase 3. Save a fresh consistent post-cutover backup before deciding whether to restore older data.
2. Stop gateway and board server, then disable the board unit:

   ```bash
   sudo systemctl stop '<GATEWAY_SERVICE>'
   sudo systemctl stop hermes-board-server.service
   sudo systemctl disable hermes-board-server.service
   ```

3. In agent, operator, and served-profile `config.yaml` files, unset/remove the entire `kanban.board_server` mapping (`socket`, `account`, `gateway_socket_group`), and restore each file's saved pre-cutover `kanban.dispatch_in_gateway` value from the manifest/config backup. If the key was absent, remove it instead of inserting a value; do not recreate an originally absent file solely for this setting. Remove boundary env values from shell profiles, units/drop-ins, and environment files as well:

   ```bash
   unset HERMES_KANBAN_SOCKET HERMES_KANBAN_BOARD_ACCOUNT HERMES_KANBAN_GATEWAY_SOCKET_GROUP
   unset HERMES_KANBAN_DB HERMES_KANBAN_BOARD HERMES_KANBAN_WORKSPACES_ROOT HERMES_KANBAN_ATTACHMENTS_ROOT
   ```

   Restore the previous gateway user/group/home, home-mode configuration, and any original `HERMES_KANBAN_HOME`. If reverting a relocation, explicitly choose which stopped tree is authoritative and copy the retained current data back to the recorded original root before repointing consumers. Do not resume against two divergent roots.

4. Restore board ownership to the recorded prior service user/group, including default/named DBs, sidecars, metadata, logs, attachments, and dispatcher controls. Restore exact pre-cutover mode/ACL exceptions from the manifest after the recursive ownership change:

   ```bash
   sudo chown -R '<PREVIOUS_SERVICE_USER>:<PREVIOUS_SERVICE_GROUP>' '<KANBAN_HOME>'
   # If restoring saved ACLs, inspect their absolute paths first, especially after relocation:
   sudo setfacl --restore='<BACKUP_DIR>/kanban-acls.txt'
   ```

   Ensure the prior dispatcher can open `.dispatcher.lock` and its own home. Do not recursively apply broad write permissions to shared or secret directories. Restore shared task-project settings only according to the recorded pre-cutover state; other users may still require them.

5. A schema downgrade is normally unnecessary. The four additive tables `board_run_tokens`, `board_reporting_tokens`, `board_event_actors`, and `board_server_meta` are ignored by non-boundary code. They are not the draft's proposed `task_runs.run_token_hash` or `task_events.actor` columns. Keep tables/triggers intact; do not hand-edit schema during routine rollback.

   If data restoration is necessary, select the verified pre-cutover database at `<BACKUP_DIR>/db/kanban.db`, or `<BACKUP_DIR>/db/kanban/boards/<slug>/kanban.db`, matching each original board. Restoring loses changes since that backup. With ALL writers/readers stopped, preserve the current DB and matching `-wal`/`-shm` together in a separate recovery location, copy the selected standalone SQLite backup into place, and ensure no stale sidecars remain beside it. Restore ownership/modes, attachments/metadata from their matching filesystem backup if needed, and run `PRAGMA integrity_check` before restart. Never mix an old main DB with new WAL/SHM files.

6. Restore pause state from the manifest. Resume each home ONLY if a successful cutover/rollback pause was recorded for that home and it was unpaused before that action; use its recorded account and absolute home. This includes `<AGENT_HERMES_HOME>`, the board private home, and the original service/profile homes as applicable. Do not resume pre-existing operator pauses. For the restored service home, use this pattern only after that manifest check:

   ```bash
   if sudo grep -Fxq 'previous_service_home_prepaused=no' '<BACKUP_DIR>/pre-cutover-state.txt' && \
      { sudo grep -Fxq 'cutover_paused_previous_service_home=yes' '<BACKUP_DIR>/pre-cutover-state.txt' || \
        sudo grep -Fxq 'rollback_paused_previous_service_home=yes' '<BACKUP_DIR>/pre-cutover-state.txt'; }; then
     sudo -u '<PREVIOUS_SERVICE_USER>' env HERMES_HOME='<PREVIOUS_SERVICE_HERMES_HOME>' \
       HERMES_KANBAN_HOME='<PREVIOUS_KANBAN_HOME>' '<HERMES_CLI>' resume
   fi
   # After reversing relocation, use the restored active root. Without relocation,
   # <KANBAN_HOME> == <PREVIOUS_KANBAN_HOME>, so this targets the same ESTOP path.
   if sudo grep -Fxq 'estop_preexisting=no' '<BACKUP_DIR>/pre-cutover-state.txt' && \
      { sudo grep -Fxq 'cutover_created_estop=yes' '<BACKUP_DIR>/pre-cutover-state.txt' || \
        sudo grep -Fxq 'rollback_created_estop=yes' '<BACKUP_DIR>/pre-cutover-state.txt'; }; then
     sudo rm -- '<PREVIOUS_KANBAN_HOME>/ESTOP'
   fi
   sudo systemctl daemon-reload
   sudo systemctl start '<GATEWAY_SERVICE>'
   hermes kanban stats
   hermes kanban list
   ```

7. Verify actual gateway UID, active root, DB reads/writes, and one disposable task's dispatcher/worker lifecycle. Confirm no boundary server is active and no stale client routing remains. Repeat the real-browser dashboard checks after rollback and record counts/evidence. Reconcile the running revision and rollback result in the operator record. Do not delete accounts, linger configuration, Yama policy, or shared-group membership blindly; review any removal separately against other host consumers.

## 11. Cutover evidence checklist

- Decisions/placeholders filled; agent privilege audit clean; UID lists disjoint; executable/config paths outside agent write access.
- Drained runs and stopped old writers; all board DB backups integrity-checked; metadata/filesystem and unit/config rollback mappings retained securely.
- Board paths/ACLs, protected parents, scratch exception, repository sharing, Yama and cross-UID procfs reads verified.
- User bus and inherited-scope-FD test passed under `hermes-board`.
- Both sockets have expected UID/group/mode; configured home/profile routing and service process identities verified.
- Agent acceptance first, operator acceptance second: exact command, revision, exit code, pass/fail/skip counts, reports, and probe cleanup recorded.
- Real dispatch/receipt/worker lifecycle observed after manifest-controlled resume; pre-existing operator pauses preserved.
- Deployed Hermes revision confirmed; acceptance outputs archived; dashboard browser check passed with screenshots inspected, counts recorded, and no FAIL outstanding. This runbook file alone is not evidence that a host cutover occurred.
