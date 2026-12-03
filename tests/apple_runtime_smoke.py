"""Exercise make -> Apple workbench -> Docker using an isolated home and SSH agent."""
import argparse
import contextlib
import json
import os
from pathlib import Path
import platform
import pwd
import re
import shlex
import shutil
import signal
import socket
import subprocess
import tempfile
import time
import uuid

REPO = Path(__file__).resolve().parents[1]
GUEST_CHECK = """set -euo pipefail
child_creator=$1 child_target=$2 child_tag=$3
test "$(id -u)" = "$4"
test "$(id -u)" != 0
test "$(sudo -n id -u)" = 0
# Rustup must be able to update its settings and Cargo must install as the
# host UID, even when the distributed toolchain was prepared by root.
project=$(mktemp -d)
(
    cd "$project"
    cargo new --name smoke_package --bin crate
    cargo install --offline --path crate
    test -x "$HOME/.cargo/bin/smoke_package"
    rustup toolchain link smoke-toolchain "$(rustc --print sysroot)"
    rustup run smoke-toolchain rustc --version
    rustup toolchain uninstall smoke-toolchain
)
rm -r "$project"
touch "$HOME/.vim/workbench-smoke"
test -S "$SSH_AUTH_SOCK"
ssh-add -T "$HOME/work/fixture.pub"
SSH_AUTH_SOCK="$HOME/.1password/agent.sock" ssh-add -T "$HOME/work/fixture.pub"
test "$(cat "$HOME/Downloads/readonly")" = original
if (echo changed >> "$HOME/Downloads/readonly") 2>/dev/null; then exit 1; fi
grep -F 'IdentityAgent' "$HOME/.ssh/config" >/dev/null
test "$(cat "$HOME/.ssh/id_ed25519_canary")" = host-key-canary
test "$(cat "$HOME/.shared_ai_cache/parent-only")" = cache
test "$(cat "$HOME/.codex/marker")" = codex
test -L "$HOME/.ssh/config-link"
test "$(readlink "$HOME/.ssh/config-link")" = config
cmp "$HOME/.ssh/config-link" "$HOME/.ssh/config"
test -L "$HOME/.ssh/unshared-link"
test ! -e "$HOME/.ssh/unshared-link"
printf '{}\n' > "$HOME/.claude.json"
if (echo changed >> "$HOME/.ssh/config") 2>/dev/null; then exit 1; fi
echo guest >> "$HOME/.ssh/known_hosts"
test "$(git config --global --get smoke.origin)" = host
test -S /var/run/docker.sock
docker version --format '{{.Server.Version}}'
docker compose version
export CHILD_IMAGE="$child_creator/$child_target:$child_tag"
(
    cd "/home/$USER/work"
    docker run --rm --network none --mount "type=bind,src=$(pwd -P),dst=/work,readonly" \\
        "$CHILD_IMAGE" sh -ec 'test "$(cat /work/shared)" = host'
)
docker compose -p "$(basename "$(dirname "$HOME")")" -f "$HOME/work/compose.yaml" \\
    run --rm --no-deps -T --user "$(id -u):$(id -g)" fixture \\
    sh -ec 'test "$(cat /work/shared)" = host; printf compose > /work/compose-result'
test "$(cat "$HOME/work/compose-result")" = compose
test -n "$DOCKERFILES_DOCKER_SSH_SOCK"
make -C "$HOME/git/fixture" test engine=docker auto_install=n \\
    "creater=$child_creator" "target=$child_target" "tag=$child_tag" \\
    "mount=$HOME/work" "work_dir=$HOME/work" 'cmd=sh child.sh'
"""
CHILD_CHECK = """set -eu
test "$(id -u)" != 0
test -S "$SSH_AUTH_SOCK"
test -w "$SSH_AUTH_SOCK"
test -z "${DOCKER_HOST:-}"
test ! -S /var/run/docker.sock
test "$(cat shared)" = host
printf '%s' child > child-result
"""
AGENT_ONLY_CHECK = """set -eu
test "$(id -u)" != 0
test "${DOCKERFILES_SSH_FILES_DISABLED:-}" = 1
test -S "$SSH_AUTH_SOCK"
test -s "$1"
test -s "$2"
ssh-add -T "$1"
if ssh-add -T "$2" >/dev/null 2>&1; then
    echo "Unexpected signing key in the forwarded agent" >&2
    exit 1
fi
test ! -S "$HOME/.1password/agent.sock"
# An unreadable mounted directory would also hide its contents from the user.
sudo -n bash -se -- "$HOME" <<'CHECK_FILES'
for directory in "$1/.ssh" "$1/.host.ssh"; do
    for entry in config config-link known_hosts id_ed25519_canary agent.sock; do
        if [ -e "$directory/$entry" ] || [ -L "$directory/$entry" ]; then
            echo "Unexpected SSH entry: $directory/$entry" >&2
            exit 1
        fi
    done
done
CHECK_FILES
"""


def split_image(image):
    named, pinned, digest = image.partition('@')
    repository, separator, tag = named.rpartition(':')
    if not separator or not repository or not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}', tag):
        raise ValueError('Supply an image with an explicit tag')
    if pinned and not re.fullmatch(r'sha256:[0-9a-f]{64}', digest):
        raise ValueError('Supply a complete SHA-256 index digest')
    creator, _, target = repository.rpartition('/')
    return creator or 'library', target, tag + pinned + digest


def check_output(*command):
    return subprocess.check_output(command, text=True).strip()


def retained_socket_roundtrip(launch, env, docker_socket):
    name = 'df-retained-sockets-' + uuid.uuid4().hex[:12]
    make = [*launch, 'autorm=n', 'cname=' + name, 'docker_socket=' + docker_socket]
    checks = r'''set -eu
test "$(id -u)" != 0
test "$DOCKERFILES_GUEST_SSH_SOCK" = "$SSH_AUTH_SOCK"
test "$SSH_AGENT_ALIAS" = "$HOME/.1password/agent.sock"
ssh-add -T "$HOME/work/fixture.pub"
SSH_AUTH_SOCK="$SSH_AGENT_ALIAS" ssh-add -T "$HOME/work/fixture.pub"
docker version --format '{{.Server.Version}}'
printf 'retained-boot=%s\n' "$(cat /proc/sys/kernel/random/boot_id)"
'''

    def attach():
        output = subprocess.check_output([*make, 'attach', 'cmd=' + checks], env=env, text=True, timeout=90)
        boots = re.findall(r'^retained-boot=([0-9a-f-]{36})$', output, re.MULTILINE)
        if len(boots) != 1:
            raise RuntimeError('Retained workbench did not complete its socket checks')
        return boots[0]

    def host_socket_permissions():
        metadata = [Path(docker_socket).stat(), (Path(env['HOME']) / '.1password/agent.sock').stat()]
        return [(info.st_uid, info.st_gid, info.st_mode) for info in metadata]

    # Stop the VM directly: make stop also deletes the retained container.
    original_permissions = host_socket_permissions()
    try:
        subprocess.run([*make, 'start'], env=env, check=True, timeout=120)
        initial_boot = attach()
        if attach() != initial_boot:
            raise RuntimeError('Reattach unexpectedly replaced the workbench VM')
        subprocess.run(['container', 'stop', name], env=env, check=True, timeout=60)
        subprocess.run([*make, 'start'], env=env, check=True, timeout=120)
        if attach() == initial_boot:
            raise RuntimeError('Retained workbench did not start a new VM')
        if host_socket_permissions() != original_permissions:
            raise RuntimeError('Workbench changed a macOS socket owner or permissions')
    finally:
        subprocess.run([*make, 'stop'], env=env, check=True, timeout=120)


def named_agent_roundtrip(launch, env, selected, other):
    make = [*launch, 'cname=df-agent-' + uuid.uuid4().hex[:12], 'ssh_files=n', 'docker_socket=n']
    selected_option = 'ssh_agent=' + str(selected)
    try:
        subprocess.run([*make, 'start', selected_option], env=env, check=True, timeout=120)
        result = subprocess.run([*make, 'attach', 'ssh_agent=' + str(other), 'cmd=true'],
                                env=env, capture_output=True, text=True, timeout=60)
        if result.returncode == 0 or 'Set ssh_agent' not in result.stderr:
            raise RuntimeError('Existing workbench did not reject a different explicit SSH agent')
        subprocess.run([*make, 'attach', selected_option, 'cmd=ssh-add -T "$HOME/work/fixture.pub"'],
                       env=env, check=True, timeout=60)
    finally:
        subprocess.run([*make, 'stop'], env=env, check=True, timeout=120)


def ambient_agent_roundtrip(launch, env, first, second):
    name = 'df-ambient-agent-' + uuid.uuid4().hex[:12]
    # An empty home exercises the macOS login agent without an IdentityAgent in ssh_config.
    with tempfile.TemporaryDirectory(prefix='ambient-', dir=Path(env['HOME']).parent) as home:
        workspace = Path(home) / 'work'
        workspace.mkdir()
        make = [*launch, 'cname=' + name, 'autorm=n', 'ssh_files=n', 'docker_socket=n', 'work_dir=' + str(workspace)]
        try:
            for current, other in ((first, second), (second, first)):
                socket, public_key = current
                other_socket, other_key = other
                login = {**env, 'HOME': home, 'SSH_AUTH_SOCK': str(socket)}
                if current == second:
                    subprocess.run(['container', 'stop', name], env=login, check=True, timeout=60)
                shutil.copy2(public_key, workspace / 'selected.pub')
                shutil.copy2(other_key, workspace / 'other.pub')
                subprocess.run([*make, 'start'], env=login, check=True, timeout=120)
                sign = 'cmd=ssh-add -T "$HOME/work/selected.pub" && ! ssh-add -T "$HOME/work/other.pub" 2>/dev/null'
                subprocess.run([*make, 'attach', sign], env=login, check=True, timeout=60)
                result = subprocess.run([*make, 'attach', 'ssh_agent=' + str(other_socket), 'cmd=true'],
                                        env=login, capture_output=True, text=True, timeout=60)
                if result.returncode == 0 or 'no recorded SSH agent source' not in result.stderr:
                    raise RuntimeError('Ambient Workbench accepted an unverified explicit SSH agent')
        finally:
            subprocess.run(['container', 'delete', '--force', name], env=env, check=True, timeout=90)


def missing_agent_alias_roundtrip(make, env, home, public_key):
    config = home / '.ssh/config'
    original = config.read_bytes()
    missing = home / '.1password/unavailable.sock'
    with socket.socket(socket.AF_UNIX) as unavailable:
        unavailable.bind(str(missing))
    try:
        config.write_text(f'Host github.com\n    IdentityAgent "{missing}"\n')
        command = ('set -eu; test -S "$SSH_AUTH_SOCK"; test -z "${SSH_AGENT_ALIAS:-}"; '
                   + 'test ! -S ' + shlex.quote(str(missing)) + '; ssh-add -T ' + shlex.quote(str(public_key)))
        subprocess.run([*make, 'docker_socket=n', 'cmd=' + command], env=env, check=True, timeout=120)
    finally:
        missing.unlink()
        config.write_bytes(original)


def linked_known_hosts_roundtrip(make, env, ssh):
    known_hosts = ssh / 'known_hosts'
    previous = known_hosts.read_bytes()
    sibling = ssh / 'known_hosts.fixture'
    sibling.write_text('fixture\n')
    command = 'cmd=set -eu; test "$(cat "$HOME/.ssh/known_hosts")" = fixture; test ! -w "$HOME/.ssh/known_hosts"'
    try:
        known_hosts.unlink()
        known_hosts.symlink_to(sibling.name)
        subprocess.run([*make, 'docker_socket=n', 'ssh_agent=n', command], env=env, check=True, timeout=120)
        known_hosts.unlink()
        os.link(sibling, known_hosts)
        subprocess.run([*make, 'docker_socket=n', 'ssh_agent=n', command], env=env, check=True, timeout=120)
    finally:
        known_hosts.unlink(missing_ok=True)
        known_hosts.touch(mode=0o600)
        known_hosts.write_bytes(previous)
        sibling.unlink()


def devcontainer_roundtrip(make, env, workspace, child_image, socket, docker_env):
    project = workspace / 'devcontainer project'
    config = project / '.devcontainer'
    config.mkdir(parents=True)
    (config / 'devcontainer.json').write_text(json.dumps({
        'image': child_image,
        'workspaceFolder': '/workspace',
        'workspaceMount': 'source=${localWorkspaceFolder},target=/workspace,type=bind',
        'runArgs': ['--network=none', '--pull=never'],
        'updateRemoteUserUID': False,
    }))
    exchange = project / 'exchange'
    exchange.write_text('from-host')
    (project / 'compose.yaml').write_text("""services:
  read:
    image: "${CHILD_IMAGE}"
    pull_policy: never
    network_mode: none
    volumes:
      - type: bind
        source: .
        target: /project
        read_only: true
        bind: {create_host_path: false}
""")
    label = 'dockerfiles.fixture=' + uuid.uuid4().hex
    script = project / 'verify.sh'
    script.write_text("""set -eu
cd "/home/$USER/work/devcontainer project"
test -z "${SSH_AUTH_SOCK:-}"
docker run --rm --network none --mount "type=bind,src=$PWD,dst=/project,readonly" \\
    "$3" sh -ec 'test "$(cat /project/exchange)" = from-host'
docker run --rm --network none -v "$PWD:/project:ro" \\
    "$3" sh -ec 'test "$(cat /project/exchange)" = from-host'
export CHILD_IMAGE=$3
for config in default explicit; do
    options=()
    if [[ $config = explicit ]]; then options=(-f "$PWD/compose.yaml"); fi
    docker compose "${options[@]}" -p "$4" run --rm --no-deps -T read \\
        sh -ec 'test "$(cat /project/exchange)" = from-host'
done
devcontainer --version
timeout 90s devcontainer up --workspace-folder "$1" --id-label "$2"
timeout 30s devcontainer exec --workspace-folder "$1" --id-label "$2" sh -ec '
    test "$(cat /workspace/exchange)" = from-host
    test ! -S /var/run/docker.sock
    test -z "${SSH_AUTH_SOCK:-}"
    printf from-devcontainer > /workspace/exchange
'
""")
    command = shlex.join(['bash', str(script), str(project), label, child_image, 'df' + uuid.uuid4().hex])
    docker = ['docker', '--host', 'unix://' + socket]
    try:
        subprocess.run([*make, 'ssh_agent=n', 'docker_socket=' + socket, 'cmd=' + command],
                       env=env, check=True)
        if exchange.read_text() != 'from-devcontainer':
            raise RuntimeError('Dev Container did not write back to the macOS workspace')
    finally:
        containers = subprocess.check_output([*docker, 'ps', '-aq', '--filter', 'label=' + label],
                                             env=docker_env, text=True).split()
        if containers:
            subprocess.run([*docker, 'rm', '--force', '--volumes', *containers], env=docker_env, check=True)


@contextlib.contextmanager
def test_agent(directory, socket):
    key = directory / 'test-key'
    subprocess.run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', key], check=True)
    with subprocess.Popen(['ssh-agent', '-D', '-a', socket], stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL) as agent:
        try:
            deadline = time.monotonic() + 5
            while not socket.is_socket():
                if agent.poll() is not None or time.monotonic() >= deadline:
                    raise RuntimeError('Disposable SSH agent did not start')
                time.sleep(0.05)
            subprocess.run(['ssh-add', key], env={**os.environ, 'SSH_AUTH_SOCK': str(socket)},
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, check=True)
            yield key.with_suffix('.pub')
        finally:
            agent.terminate()


@contextlib.contextmanager
def docker_test_agent(docker, env, image, public_key, lifetime=180):
    # The Docker daemon resolves bind sources in its own VM. A private volume
    # gives only these test containers access to this second disposable agent.
    volume = subprocess.check_output([*docker, 'volume', 'create'], env=env, text=True).strip()
    with contextlib.ExitStack() as cleanup:
        cleanup.callback(subprocess.run, [*docker, 'volume', 'rm', volume], env=env, check=True,
                         stdout=subprocess.DEVNULL)
        mountpoint = subprocess.check_output([*docker, 'volume', 'inspect', '--format', '{{.Mountpoint}}', volume],
                                             env=env, text=True).strip()
        setup = """set -eu
useradd -u "$1" -o -m fixture_agent
chown fixture_agent /agent
exec sudo -u fixture_agent ssh-agent -a /agent/ssh.sock bash -eu -c '
    ssh-keygen -q -t ed25519 -N "" -f /tmp/fixture-key
    ssh-add /tmp/fixture-key >/dev/null 2>&1
    rm /tmp/fixture-key
    mv /tmp/fixture-key.pub /agent/ready.pub
    exec sleep "$1"
' agent "$2"
"""
        container = subprocess.check_output([
            *docker, 'run', '--pull', 'never', '--detach', '--network', 'none',
            '--mount', 'type=volume,source=' + volume + ',target=/agent',
            '--entrypoint', '/bin/bash', image, '-c', setup, 'bash', str(os.getuid()), str(lifetime),
        ], env=env, text=True).strip()
        cleanup.callback(subprocess.run, [*docker, 'rm', '--force', container], env=env, check=True,
                         stdout=subprocess.DEVNULL)
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            ready = subprocess.run([*docker, 'exec', container, 'cat', '/agent/ready.pub'],
                                   env=env, capture_output=True)
            if ready.returncode == 0:
                public_key.write_bytes(ready.stdout)
                break
            time.sleep(0.1)
        else:
            raise RuntimeError('Docker fixture agent did not become ready')
        yield mountpoint + '/ssh.sock'


def raw_nested_binds(make, env, workspace, docker_image, docker_socket, daemon_agent):
    # Choose a path outside every default share. -w selects the directory and
    # mount= makes it available at the same absolute path to both engines.
    project = workspace.parents[1] / 'additional project'
    project.mkdir()
    for name in ('fixture.pub', 'nested.pub'):
        shutil.copy2(workspace / name, project / name)
    (project / 'exchange').write_text('host')
    (project / 'verify-agent.sh').write_text("""set -eu
test "$(id -u)" != 0
ssh-add -T /project/nested.pub
if ssh-add -T /project/fixture.pub >/dev/null 2>&1; then exit 1; fi
test "$(cat /project/exchange)" = host
if touch /project/unexpected 2>/dev/null; then exit 1; fi
""")
    # Compose resolves relative project paths in the client and socket bind
    # sources in the daemon. Pass the daemon's explicit socket source to it.
    (project / 'compose.yaml').write_text("""services:
  verify:
    image: "${CHILD_IMAGE}"
    pull_policy: never
    network_mode: none
    user: "${CHILD_USER}"
    entrypoint: ["/bin/bash", "/project/verify-agent.sh"]
    environment:
      SSH_AUTH_SOCK: /agent
    volumes:
      - type: bind
        source: "${DOCKERFILES_DOCKER_SSH_SOCK:?missing daemon agent}"
        target: /agent
        read_only: true
        bind: {create_host_path: false}
      - type: bind
        source: .
        target: /project
        read_only: true
        bind: {create_host_path: false}
""")
    (project / 'raw-binds.sh').write_text("""set -euo pipefail
cd "$1"
export CHILD_IMAGE=$2 CHILD_USER=$(id -u):$(id -g)
ssh-add -T fixture.pub
if ssh-add -T nested.pub >/dev/null 2>&1; then exit 1; fi
common=(--network none --user "$CHILD_USER" --env SSH_AUTH_SOCK=/agent --entrypoint /bin/bash)
docker run --rm "${common[@]}" --mount "type=bind,src=$SSH_AUTH_SOCK,dst=/agent,readonly" \\
    --mount "type=bind,src=$PWD,dst=/project,readonly" "$CHILD_IMAGE" /project/verify-agent.sh
child=$(docker create "${common[@]}" -v "$HOME/.1password/agent.sock:/agent:ro" \\
    -v "$PWD:/project:ro" "$CHILD_IMAGE" /project/verify-agent.sh)
trap 'docker rm -f "$child" >/dev/null' EXIT
docker start --attach "$child"
test "$(docker inspect --format '{{.State.ExitCode}}' "$child")" = 0
docker compose -p "$3" run --rm --no-deps -T verify
template go
make d-attach "TARGET=${CHILD_IMAGE%:*}" "VERSION=${CHILD_IMAGE##*:}" 'OPT=--rm --interactive --network none --pull never' <<'PROJECT'
set -eu
test "$(id -u)" != 0
test "$(cat exchange)" = host
test -z "${GIT_SSH_COMMAND+x}"
ssh-add -T nested.pub
if ssh-add -T fixture.pub >/dev/null 2>&1; then exit 1; fi
for alias in "$HOME/.1password/agent.sock" "$(ssh -G github.com 2>/dev/null | sed -n 's/^identityagent //p')"; do
    SSH_AUTH_SOCK="$alias" ssh-add -T nested.pub
    if SSH_AUTH_SOCK="$alias" ssh-add -T fixture.pub >/dev/null 2>&1; then exit 1; fi
done
printf template > template-result
PROJECT
parent_version=$(docker version --format '{{.Server.Version}}')
api=(--rm --network none --mount 'type=bind,src=/var/run/docker.sock,dst=/var/run/docker.sock')
socket_gid=$(docker run "${api[@]}" --entrypoint stat "$CHILD_IMAGE" -c %g /var/run/docker.sock)
child_version=$(docker run "${api[@]}" --user "$CHILD_USER" --group-add "$socket_gid" --entrypoint /bin/sh "$CHILD_IMAGE" \\
    -ec 'test "$(id -u)" != 0; test -w /var/run/docker.sock; exec /usr/bin/docker version --format "{{.Server.Version}}"')
test -n "$parent_version" && test "$parent_version" = "$child_version"
docker run --rm --network none --user "$CHILD_USER" -v "$PWD:/project" --entrypoint /bin/sh \\
    "$CHILD_IMAGE" -ec 'printf nested-docker > /project/result'
""")
    command = shlex.join(['bash', str(project / 'raw-binds.sh'), str(project), docker_image,
                          'df' + uuid.uuid4().hex])
    subprocess.run([*make, 'mount=' + str(project), 'work_dir=' + str(project),
                    'docker_socket=' + docker_socket, 'docker_ssh_agent=' + daemon_agent,
                    'cmd=' + command], env=env, check=True)
    if ((project / 'result').read_text() != 'nested-docker' or
            (project / 'template-result').read_text() != 'template' or (project / 'unexpected').exists()):
        raise RuntimeError('Nested bind lost the host write or its read-only restriction')


def named_ai_roundtrip(engine, image, env, workspace, docker_socket, daemon_agent):
    creator, _, tag = split_image(image)
    guest_home = '/home/' + pwd.getpwuid(os.getuid()).pw_name
    expected, other = ('fixture.pub', 'daemon.pub') if engine == 'apple' else ('daemon.pub', 'fixture.pub')
    extra = workspace.parents[1] / ('extra share ' + engine)
    extra.mkdir()
    (extra / 'marker').write_text('named-session-mount')
    for tool in ('claude', 'codex'):
        name = 'df-named-ai-' + uuid.uuid4().hex[:12]
        ready, finish, denied = (workspace / (name + suffix) for suffix in ('.ready', '.finish', '.denied'))
        make = ['make', '-C', str(REPO), 'target=' + tool, 'engine=' + engine, 'auto_install=n',
                'creater=' + creator, 'tag=' + tag, 'cname=' + name, 'work_dir=' + str(workspace),
                'mount=' + str(extra), 'ssh_files=n', 'gpg_files=n', 'ssh_agent=' + env['SSH_AUTH_SOCK'],
                'docker_socket=' + (docker_socket if engine == 'apple' else '/var/run/docker.sock'),
                'docker_ssh_agent=' + daemon_agent, 'apple_rootfs=n', 'AI_TOOLS=on-demand',
                'SKILLS_BOOTSTRAP=0', 'ECC_BOOTSTRAP=0']
        start = shlex.join(['sh', '-ec', 'test "$(id -u)" = "$1"; test "$HOME" = "$2"; '
                            'test "$PWD" = "$3"; touch "$4"; while test ! -f "$5"; do sleep 0.2; done',
                            'start', str(os.getuid()), guest_home, str(workspace), str(ready), str(finish)])
        check = shlex.join(['sh', '-ec', '''
            test "$(id -u)" = "$1"
            test "$(id -u)" != 0
            test "$HOME" = "$2"
            test "$PWD" = "$3"
            test "$4" = 'two words'
            command -v claude
            command -v codex
            ssh-keygen -l -f "$5" >/dev/null
            ssh-keygen -l -f "$6" >/dev/null
            ssh-add -T "$5"
            if ssh-add -T "$6" >/dev/null 2>&1; then exit 1; fi
            test "$(cat "$7/marker")" = named-session-mount
            docker version --format '{{.Server.Version}}'
        ''', 'attach', str(os.getuid()), guest_home, str(workspace), 'two words',
                            str(workspace / expected), str(workspace / other), str(extra)])
        with subprocess.Popen([*make, 'start', tool.upper() + '_CMD=' + start], env=env,
                              stdin=subprocess.DEVNULL, start_new_session=True) as process:
            try:
                deadline = time.monotonic() + 120
                while not ready.exists():
                    if process.poll() is not None or time.monotonic() >= deadline:
                        raise RuntimeError(f'{engine} {tool} did not start as the expected user')
                    time.sleep(0.2)
                subprocess.run([*make, 'attach', 'cmd=' + check], env=env, check=True, timeout=60)
                other_socket = env['SSH_AUTH_SOCK'] if engine == 'apple' else daemon_agent
                for option, value, diagnostic in (('docker_socket', other_socket, 'docker_socket'),
                                                  ('docker_ssh_agent', '/var/run/docker.sock', 'docker_ssh_agent'),
                                                  ('mount', str(extra.parent), 'requested mount'),
                                                  ('work_dir', str(extra), 'work_dir')):
                    attempt = subprocess.run([*make, 'attach', option + '=' + value,
                                              'cmd=' + shlex.join(['touch', str(denied)])],
                                             env=env, capture_output=True, text=True, timeout=60)
                    if attempt.returncode == 0 or diagnostic not in attempt.stderr or denied.exists():
                        raise RuntimeError(f'{engine} {tool} did not reject changed {option} before execution')
                root_rejected = subprocess.run([*make, 'attach', 'root=y', 'work_dir=' + str(extra),
                                                'cmd=' + shlex.join(['touch', str(denied)])],
                                               env=env, capture_output=True, text=True, timeout=60)
                if root_rejected.returncode == 0 or 'work_dir' not in root_rejected.stderr or denied.exists():
                    raise RuntimeError(f'{engine} {tool} executed in the wrong project as root')
                subprocess.run([*make, 'attach', 'cmd=' + check], env=env, check=True, timeout=60)
                root_check = shlex.join(['sh', '-ec', 'test "$(id -u)" = 0 && test "$PWD" = "$1"', 'check', str(workspace)])
                subprocess.run([*make, 'attach', 'root=y', 'cmd=' + root_check],
                               env=env, check=True, timeout=60)
            finally:
                finish.touch()
                try:
                    process.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(process.pid, signal.SIGTERM)
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        with contextlib.suppress(ProcessLookupError):
                            os.killpg(process.pid, signal.SIGKILL)
                        process.wait(timeout=5)
                    subprocess.run([*make, 'stop'], env=env, check=True, timeout=60)
            if process.returncode != 0:
                raise RuntimeError(f'{engine} {tool} exited with {process.returncode}')
        print(f'{engine} {tool}: verified named startup, attach, explicit root and all four mismatches', flush=True)


def smoke(image, child_image, docker_socket, docker_image, ai_image=None, docker_ai_image=None):
    if platform.system() != 'Darwin' or platform.machine() != 'arm64':
        raise RuntimeError('Run on an Apple silicon Mac with Apple container and a local Docker daemon')
    creator, target, tag = split_image(image)
    if target != 'workbench':
        raise ValueError('The Apple image must have the form <creator>/workbench:<tag>')
    child = split_image(child_image)
    subprocess.run(['container', 'image', 'inspect', image], check=True, stdout=subprocess.DEVNULL)
    if ai_image:
        ai_creator, ai_target, ai_tag = split_image(ai_image)
        if ai_target != 'claude-codex':
            raise ValueError('The Apple AI image must have the form <creator>/claude-codex:<tag>')
        subprocess.run(['container', 'image', 'inspect', ai_image], check=True, stdout=subprocess.DEVNULL)
    if not docker_socket:
        endpoint = os.environ.get('DOCKER_HOST', '') if not os.environ.get('DOCKER_CONTEXT') else ''
        endpoint = endpoint or check_output('docker', 'context', 'inspect', '--format', '{{.Endpoints.docker.Host}}')
        if not endpoint.startswith('unix://'):
            raise ValueError('Specify a local Docker daemon with --docker-socket <path>')
        docker_socket = endpoint[len('unix://'):]
    docker_socket = str(Path(docker_socket).resolve(strict=True))
    docker_env = os.environ.copy()
    for key in ('DOCKER_CONTEXT', 'DOCKER_HOST', 'DOCKER_TLS_VERIFY', 'DOCKER_CERT_PATH'):
        docker_env.pop(key, None)
    subprocess.run(['docker', '--host', 'unix://' + docker_socket, 'image', 'inspect', child_image],
                   env=docker_env, stdout=subprocess.DEVNULL, check=True)
    if docker_ai_image:
        if not ai_image or split_image(docker_ai_image)[1] != 'claude-codex':
            raise ValueError('Named AI checks require both Apple and Docker <creator>/claude-codex:<tag> images')
        subprocess.run(['docker', '--host', 'unix://' + docker_socket, 'image', 'inspect', docker_ai_image],
                       env=docker_env, stdout=subprocess.DEVNULL, check=True)

    if docker_image:
        docker = ['docker', '--host', 'unix://' + docker_socket]
        subprocess.run([*docker, 'image', 'inspect', docker_image], env=docker_env,
                       stdout=subprocess.DEVNULL, check=True)
        # Query the daemon-side inodes without issuing SSH-agent requests.
        socket_metadata = [*docker, 'run', '--pull', 'never', '--rm', '--network', 'none',
                           '--mount', 'type=bind,src=/var/run/docker.sock,dst=/daemon.sock,readonly',
                           '--mount', 'type=bind,src=/run/host-services/ssh-auth.sock,dst=/agent.sock,readonly',
                           '--entrypoint', 'stat', child_image, '-c', '%u:%g:%a', '/daemon.sock', '/agent.sock']
        original_sockets = subprocess.check_output(socket_metadata, env=docker_env)

    # Docker Desktop shares /private/tmp; macOS's per-user TMPDIR may be too
    # long for a sockaddr_un or invisible to a second daemon.
    with tempfile.TemporaryDirectory(prefix='df-smoke-', dir='/private/tmp') as directory:
        private = Path(directory)
        home = private / 'test home'
        workspace = home / 'work'
        checkout = home / 'git/fixture'
        ssh = home / '.ssh'
        downloads = home / 'Downloads'
        socket = home / '.1password/agent.sock'
        for path in (workspace, checkout, ssh, downloads, socket.parent):
            path.mkdir(parents=True)
        (workspace / 'check.sh').write_text(GUEST_CHECK)
        (workspace / 'child.sh').write_text(CHILD_CHECK)
        (workspace / 'agent-only.sh').write_text(AGENT_ONLY_CHECK)
        (workspace / 'shared').write_text('host')
        (workspace / 'compose.yaml').write_text(
            'services:\n'
            '  fixture:\n'
            '    image: "${CHILD_IMAGE}"\n'
            '    pull_policy: never\n'
            '    network_mode: none\n'
            '    volumes: ["./:/work"]\n'
        )
        (downloads / 'readonly').write_text('original')
        (ssh / 'config').write_text('Host github.com\n    IdentityAgent "' + str(socket) + '"\n')
        (ssh / 'config').chmod(0o600)
        (ssh / 'config-link').symlink_to('config')
        (private / 'host-only').write_text('unshared')
        (ssh / 'unshared-link').symlink_to(private / 'host-only')
        (ssh / 'known_hosts').touch(mode=0o600)
        (ssh / 'id_ed25519_canary').write_text('host-key-canary')
        (ssh / 'id_ed25519_canary').chmod(0o600)
        ai_state = home / '.shared_ai_cache'
        (ai_state / '.codex').mkdir(parents=True)
        (ai_state / '.codex/marker').write_text('codex')
        (ai_state / 'parent-only').write_text('cache')
        (home / '.gitconfig').write_text('[smoke]\n    origin = host\n')
        shutil.copy2(REPO / 'Makefile', checkout)
        shutil.copytree(REPO / 'version', checkout / 'version')
        shutil.copytree(REPO / 'scripts', checkout / 'scripts', ignore=shutil.ignore_patterns('__pycache__'))
        # The AI image uses the same Ubuntu user/system tools. Run its real
        # entrypoint with offline tool-update fixtures in a fresh workbench VM.
        ai_cache = private / 'ai-cache'
        ai_config = private / 'ai-config'
        ai_cache.mkdir()
        ai_config.mkdir()
        ai_cache.chmod(0o777)
        (ai_cache / 'sentinel').write_text('existing')
        (ai_config / 'setting').write_text('shared')
        ai_volumes = [
            '--volume', str(REPO / 'dockerfiles/claude-codex/exec_user.sh') + ':/fixture/exec_user.sh:ro',
            '--volume', str(REPO / 'dockerfiles/claude-codex/ai-session.sh') + ':/usr/local/lib/dockerfiles/ai-session.sh:ro',
            '--volume', str(REPO / 'tests/ai-user-smoke.sh') + ':/fixture/test.sh:ro',
            '--volume', str(REPO / 'tests/ai-toolchains-smoke.sh') + ':/fixture/compilers.sh:ro',
            '--volume', str(ai_cache) + ':/home/ai_fixture/.codex',
            '--volume', str(ai_config) + ':/home/ai_fixture/.codex-cstm:ro',
        ]
        env = {'HOME': str(home), 'PATH': os.environ['PATH'], 'LC_ALL': 'C'}
        launch = ['make', '-C', str(checkout), 'engine=apple', 'auto_install=n', 'target=workbench',
                  'creater=' + creator, 'tag=' + tag, 'work_dir=' + str(workspace)]
        make = [*launch, 'test']
        linked_known_hosts_roundtrip(make, env, ssh)
        devcontainer_roundtrip(make, env, workspace, child_image, docker_socket, docker_env)
        # The fixture IdentityAgent has not started. Docker should still work
        # without introducing a different SSH identity into nested launchers.
        no_agent = ('set -eu; test -z "${SSH_AUTH_SOCK:-}${DOCKERFILES_DOCKER_SSH_SOCK:-}"; '
                    'test -z "${DOCKERFILES_SSH_AGENT_DISABLED:-}"; docker version --format "{{.Server.Version}}"')
        subprocess.run([*make, 'docker_socket=' + docker_socket, 'cmd=' + no_agent], env=env, check=True)
        with test_agent(private, socket) as public_key:
            shutil.copy2(public_key, workspace / 'fixture.pub')
            if docker_ai_image:
                endpoint = 'unix://' + docker_socket
                named_env = {**env, 'SSH_AUTH_SOCK': str(socket), 'DOCKER_HOST': endpoint}
                with docker_test_agent(['docker', '--host', endpoint], named_env, docker_ai_image,
                                       workspace / 'daemon.pub', lifetime=1800) as daemon_agent:
                    for engine, selected in (('apple', ai_image), ('docker', docker_ai_image)):
                        named_ai_roundtrip(engine, selected, named_env, workspace, docker_socket, daemon_agent)
            missing_agent_alias_roundtrip(make, {**env, 'SSH_AUTH_SOCK': str(socket)}, home, workspace / 'fixture.pub')
            retained_socket_roundtrip(launch, env, docker_socket)
            command = shlex.join(['bash', str(workspace / 'check.sh'), *child, str(os.getuid())])
            subprocess.run([*make, 'docker_socket=' + docker_socket, 'cmd=' + command], env=env, check=True)
            if (workspace / 'child-result').read_text() != 'child' or (ssh / 'known_hosts').read_text() != 'guest\n':
                raise RuntimeError('Host did not receive the expected guest writes')
            if (workspace / 'child-result').stat().st_uid != os.getuid():
                raise RuntimeError('Nested Docker wrote the wrong file owner')
            if (ai_state / '.claude.json').read_text() != '{}\n':
                raise RuntimeError('Workbench cache alias did not update the shared AI state')
            if (downloads / 'readonly').read_text() != 'original':
                raise RuntimeError('Download fixture changed')
            disabled = ('set -eu; test -z "${SSH_AUTH_SOCK:-}"; test ! -S "$HOME/.1password/agent.sock"; '
                        'test ! -S /var/run/docker.sock; test -z "${DOCKERFILES_DOCKER_SSH_SOCK:-}"; '
                        'test "${DOCKERFILES_SSH_AGENT_DISABLED:-}" = 1')
            subprocess.run([*make, 'ssh_agent=n', 'docker_socket=n', 'cmd=' + disabled], env=env, check=True)
            agent_keys = private / 'ssh-dir-test'
            agent_keys.mkdir()
            ssh_alias = ssh / 'agent.sock'
            with test_agent(agent_keys, ssh_alias) as ssh_key:
                named_agent_roundtrip(launch, env, socket, ssh_alias)
                ambient_agent_roundtrip(launch, env, (socket, public_key), (ssh_alias, ssh_key))
                shutil.copy2(ssh_key, workspace / 'ssh-dir.pub')
                (ssh / 'config').write_text('Host github.com\n    IdentityAgent "' + str(ssh_alias) + '"\n')
                shutil.copy2(ssh_key, ai_cache / 'fixture.pub')
                subprocess.run([
                    'container', 'run', '--rm', '--network', 'none', '--ssh', *ai_volumes,
                    '--env', 'SSH_AGENT_ALIAS=/home/ai_fixture/.ssh/agent.sock',
                    '--env', 'DOCKERFILES_APPLE_SSH_LINKS={}',
                    '--volume', str(ssh_alias) + ':/home/ai_fixture/.ssh/agent.sock',
                    '--volume', str(ssh / 'known_hosts') + ':/home/ai_fixture/.ssh/known_hosts:ro',
                    '--entrypoint', '/bin/bash', image, '/fixture/test.sh',
                ], env={**env, 'SSH_AUTH_SOCK': str(ssh_alias)}, check=True)
                if not (ai_cache / 'from-guest').is_file():
                    raise RuntimeError('AI entrypoint lost write access to its cache')
                check_alias = ('set -eu; test ! -w "$HOME/.host.ssh"; '
                               'SSH_AUTH_SOCK="$HOME/.ssh/agent.sock" ssh-add -T "$HOME/work/ssh-dir.pub"')
                subprocess.run([*make, 'docker_socket=n', 'cmd=' + check_alias], env=env, check=True)
                # Host SSH config selects the second agent even when its files are
                # withheld from the guest and SSH_AUTH_SOCK points to the first.
                restricted_env = {**env, 'SSH_AUTH_SOCK': str(socket)}
                sign = shlex.join(['bash', str(workspace / 'agent-only.sh'),
                                   str(workspace / 'ssh-dir.pub'), str(workspace / 'fixture.pub')])
                subprocess.run([*make, 'docker_socket=n', 'ssh_files=n', 'cmd=' + sign],
                               env=restricted_env, check=True)
                if ai_image:
                    # Keep CLI updates offline while checking SSH and compilers as the guest.
                    cached_claude = ai_state / '.claude/.dockerfiles-tools/aarch64/claude'
                    cached_claude.parent.mkdir(parents=True)
                    cached_claude.write_text('#!/bin/sh\nexit 1\n')
                    cached_claude.chmod(0o700)
                    compiler_test = workspace / 'ai-toolchains.sh'
                    shutil.copy2(REPO / 'tests/ai-toolchains-smoke.sh', compiler_test)
                    checks = shlex.join(['bash', '-ec', sign + ' && ' + shlex.join(['bash', str(compiler_test)])])
                    for tool in ('claude', 'codex'):
                        subprocess.run([
                            'make', '-C', str(checkout), 'test', 'engine=apple', 'auto_install=n',
                            'target=' + tool, 'creater=' + ai_creator, 'tag=' + ai_tag,
                            'work_dir=' + str(workspace), 'docker_socket=n', 'ssh_files=n',
                            'AI_TOOLS=cached', 'SKILLS_BOOTSTRAP=0', tool.upper() + '_CMD=' + checks,
                        ], env=restricted_env, check=True)
            (ssh / 'config').write_text('Host github.com\n    IdentityAgent "' + str(socket) + '"\n')
            if docker_image:
                docker_creator, docker_target, docker_tag = split_image(docker_image)
                if docker_target != 'workbench':
                    raise ValueError('The Docker image must have the form <creator>/workbench:<tag>')
                linked_known_hosts_roundtrip(
                    [*make, 'engine=docker', 'creater=' + docker_creator, 'tag=' + docker_tag],
                    {**env, 'DOCKER_HOST': 'unix://' + docker_socket}, ssh)
                nested = workspace / 'nested-ssh.sh'
                nested.write_text("""set -eu
make -C "$HOME/git/fixture" test engine=docker auto_install=n target=workbench \\
    "creater=$1" "tag=$2" "work_dir=$HOME/work" \\
    'cmd=bash "$HOME/work/sign.sh"'
""")
                (workspace / 'sign.sh').write_text("""set -eu
for agent in "$SSH_AUTH_SOCK" "$HOME/.1password/agent.sock"; do
    if ! [ -S "$agent" ]; then echo "Missing nested agent socket: $agent" >&2; exit 1; fi
    SSH_AUTH_SOCK="$agent" ssh-add -T "$HOME/work/nested.pub"
done
""")
                with docker_test_agent(docker, docker_env, docker_image, workspace / 'nested.pub') as daemon_agent:
                    docker_make = [*make, 'engine=docker', 'creater=' + docker_creator, 'tag=' + docker_tag,
                                   'docker_ssh_agent=' + daemon_agent]
                    missing_agent_alias_roundtrip(docker_make, {**env, 'SSH_AUTH_SOCK': str(socket),
                                                               'DOCKER_HOST': 'unix://' + docker_socket},
                                                  home, workspace / 'nested.pub')
                    raw_nested_binds(make, env, workspace, docker_image, docker_socket, daemon_agent)
                    command = shlex.join(['bash', str(nested), docker_creator, docker_tag])
                    subprocess.run([*make, 'docker_socket=' + docker_socket, 'docker_ssh_agent=' + daemon_agent,
                                    'cmd=' + command], env=env, check=True)
                    (workspace / 'nested-agent-only.sh').write_text("""set -eu
cd "$HOME/work"
bash agent-only.sh fixture.pub nested.pub
# Give nested make a local SSH file to discover if it loses the inherited restriction.
mkdir -p "$HOME/.ssh"
printf guest > "$HOME/.ssh/id_ed25519_canary"
make -C "$HOME/git/fixture" test engine=docker auto_install=n target=workbench \\
    "creater=$1" "tag=$2" "work_dir=$HOME/work" 'cmd=cd "$HOME/work" && bash agent-only.sh nested.pub fixture.pub'
""")
                    command = shlex.join(['bash', str(workspace / 'nested-agent-only.sh'), docker_creator, docker_tag])
                    subprocess.run([*make, 'docker_socket=' + docker_socket, 'docker_ssh_agent=' + daemon_agent,
                                    'ssh_files=n', 'cmd=' + command], env=env, check=True)
                    if (ssh / 'id_ed25519_canary').read_text() != 'host-key-canary':
                        raise RuntimeError('A guest wrote through to the host SSH key fixture')
                guest = ('set -eu; test -w /var/run/docker.sock; test -w "$SSH_AUTH_SOCK"; '
                         'docker version --format "{{.Server.Version}}"; '
                         'python3 -c \'import os,socket; s=socket.socket(socket.AF_UNIX); '
                         's.connect(os.environ["SSH_AUTH_SOCK"]); s.close()\'')
                subprocess.run(['make', '-C', str(checkout), 'test', 'engine=docker', 'auto_install=n',
                                'target=workbench', 'creater=' + docker_creator, 'tag=' + docker_tag,
                                'work_dir=' + str(workspace), 'cmd=' + guest],
                               env={**env, 'DOCKER_HOST': 'unix://' + docker_socket}, check=True)
                if subprocess.check_output(socket_metadata, env=docker_env) != original_sockets:
                    raise RuntimeError('Docker workbench changed the daemon-side socket permissions')
    print('Apple workbench, disposable SSH signing, file permissions and nested Docker checks passed.')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--image', default='hinoshiba/workbench:latest', help='Locally available Apple workbench image')
    parser.add_argument('--child-image', default='alpine:3.20', help='Locally available Docker image with POSIX sh')
    parser.add_argument('--docker-socket', help='Local Docker daemon socket (defaults to selected Docker endpoint)')
    parser.add_argument('--docker-image', help='Also verify a Docker Desktop workbench image and socket metadata')
    parser.add_argument('--ai-image', default=os.environ.get('APPLE_AI_IMAGE'),
                        help='Also verify SSH signing and offline compilers in both Apple AI launchers')
    parser.add_argument('--docker-ai-image', default=os.environ.get('DOCKER_AI_IMAGE'),
                        help='With --ai-image, verify named Claude and Codex sessions on both engines')
    options = parser.parse_args()
    smoke(options.image, options.child_image, options.docker_socket, options.docker_image, options.ai_image,
          options.docker_ai_image)
