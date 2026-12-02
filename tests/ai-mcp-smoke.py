#!/usr/bin/env python3
"""Exercise local stdio MCP registration in the real Claude and Codex guests."""
import argparse
import json
import os
import runpy
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

NAME = 'dockerfiles-mcp-fixture'


def serve():
    for line in sys.stdin:
        message = json.loads(line)
        method = message['method']
        if method in ('initialize', 'notifications/initialized', 'tools/list'):
            with Path(__file__).with_suffix('.events').open('a') as events:
                print(method, file=events)
        if 'id' not in message:
            continue
        response = {'jsonrpc': '2.0', 'id': message['id']}
        if method == 'initialize':
            response['result'] = {'protocolVersion': message['params']['protocolVersion'],
                                  'capabilities': {'tools': {}}, 'serverInfo': {'name': NAME, 'version': '1'}}
        elif method == 'tools/list':
            response['result'] = {'tools': [{'name': 'fixture_status', 'description': 'Read fixture status',
                                              'inputSchema': {'type': 'object', 'properties': {}}}]}
        elif method == 'ping':
            response['result'] = {}
        else:
            response['error'] = {'code': -32601, 'message': 'Method not found'}
        print(json.dumps(response), flush=True)


def check_codex_tools():
    # The app-server can discover MCP tools without starting a model turn.
    with subprocess.Popen(['codex', 'app-server'], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, text=True) as process:
        timeout = threading.Timer(30, process.kill)
        timeout.start()
        try:
            def request(number, method, params):
                print(json.dumps(dict(id=number, method=method, params=params)), file=process.stdin, flush=True)
                for line in process.stdout:
                    reply = json.loads(line)
                    if reply.get('id') == number:
                        return reply['result']
                raise RuntimeError('Codex app-server did not complete ' + method)

            request(1, 'initialize', {'clientInfo': {'name': NAME, 'title': NAME, 'version': '1'}})
            print('{"method":"initialized"}', file=process.stdin, flush=True)
            result = request(2, 'mcpServerStatus/list', {})
            if not any(server['name'] == NAME and 'fixture_status' in server['tools'] for server in result['data']):
                raise RuntimeError('Codex did not discover the stdio tool')
        finally:
            timeout.cancel()
            timeout.join()
            if process.poll() is None:
                process.terminate()


def client(tool):
    subprocess.run([tool, '--version'], check=True)
    runpy.run_path(str(Path(__file__).with_name('ai-plugin-probe.py')))['offline']()
    command = [tool, 'mcp']
    server = ['python3', str(Path(__file__).resolve()), '--serve']
    scope = ['--scope', 'user'] if tool == 'claude' else []
    transport = ['--transport', 'stdio'] if tool == 'claude' else []
    subprocess.run([*command, 'add', *scope, *transport, NAME, '--', *server], check=True)
    try:
        if tool == 'claude':
            subprocess.run([*command, 'get', NAME], check=True)
            subprocess.run([*command, 'list'], check=True)
            events = Path(__file__).with_suffix('.events').read_text().splitlines()
            for method in ('initialize', 'notifications/initialized', 'tools/list'):
                if method not in events:
                    raise RuntimeError('Missing MCP method ' + method)
        else:
            record = json.loads(subprocess.check_output([*command, 'get', NAME, '--json']))
            names = json.loads(subprocess.check_output([*command, 'list', '--json']))
            expected = record['transport']
            if (record['name'] != NAME or not record['enabled'] or expected['type'] != 'stdio' or
                    [expected['command'], *expected['args']] != server or NAME not in [item['name'] for item in names]):
                raise RuntimeError('Codex did not persist the configured stdio server')
            check_codex_tools()
    finally:
        subprocess.run([*command, 'remove', NAME, *scope], check=True)
    if subprocess.run([*command, 'get', NAME], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0:
        raise RuntimeError('Removed MCP server is still registered')


def smoke(image):
    from apple_runtime_smoke import REPO, split_image
    creator, target, tag = split_image(image)
    if target != 'claude-codex':
        raise ValueError('Use an installed claude-codex image with an explicit tag')
    subprocess.run(['container', 'image', 'inspect', image], stdout=subprocess.DEVNULL, check=True)
    with tempfile.TemporaryDirectory(prefix='df-mcp-', dir='/private/tmp') as directory:
        home = Path(directory)
        project = home / 'work'
        project.mkdir()
        fixture = project / Path(__file__).name
        shutil.copyfile(__file__, fixture)
        shutil.copyfile(REPO / 'tests/ai-plugin-probe.py', project / 'ai-plugin-probe.py')
        env = {k: os.environ[k] for k in ('PATH', 'CONTAINER_APP_ROOT') if k in os.environ}
        env.update(HOME=str(home), XDG_CONFIG_HOME=str(home / '.config'), LC_ALL='C')
        base = ['make', '-C', str(REPO), 'test', 'engine=apple', 'auto_install=n', 'apple_rootfs=n',
                f'creater={creator}', f'tag={tag}', f'work_dir={project}', 'AI_TOOLS=on-demand',
                'ai_build=n', 'SKILLS_BOOTSTRAP=0', 'ECC_BOOTSTRAP=0', 'ssh_agent=n', 'ssh_files=n', 'docker_socket=n']
        for tool in ('claude', 'codex'):
            guest = shlex.join(['python3', str(fixture), '--client', tool])
            subprocess.run([*base, 'target=' + tool, tool.upper() + '_CMD=' + guest], env=env, timeout=180, check=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--image', help='Installed Apple AI image with an explicit tag')
    mode.add_argument('--serve', action='store_true', help=argparse.SUPPRESS)
    mode.add_argument('--client', choices=('claude', 'codex'), help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.serve:
        serve()
    elif args.client:
        client(args.client)
    else:
        smoke(args.image)
