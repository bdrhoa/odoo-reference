#!/usr/bin/env python3
"""Odoo branch environment selector. Installed as a standalone post-checkout hook."""
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys

PREFIX = 'poc/kount-run-'
BASE = 'odoo20-reference'
# Runs created before the Odoo 20 upgrade keep their odoo19-poc- projects.
POC_PROJECT = 'odoo(?:19|20)-poc-'


def git(*args):
    return subprocess.check_output(['git', *args], text=True).strip()


def store():
    root = Path(git('rev-parse', '--show-toplevel'))
    if not (root / '.git').is_dir():
        raise ValueError('Use the primary checkout for Odoo branches.')
    directory = root / '.git/odoo-runs'
    directory.mkdir(mode=0o700, exist_ok=True)
    return directory


def install():
    hooks = store().parent / 'hooks'
    hook = hooks / 'post-checkout'
    if Path(git('rev-parse', '--git-path', 'hooks/post-checkout')).resolve() != hook:
        raise ValueError('Custom Git hooks path detected. See README for hook setup.')
    hooks.mkdir(exist_ok=True)
    content = Path(__file__).read_bytes()
    if hook.exists():
        if hook.read_bytes() == content:
            return
        if b'Odoo branch environment selector.' not in hook.read_bytes()[:120]:
            raise ValueError('Existing post-checkout hook preserved. See README for hook setup.')
    temp = hooks / f'post-checkout-{os.getpid()}'
    temp.write_bytes(content)
    temp.chmod(0o700)
    temp.replace(hook)


def generate(path, project=None, port=None):
    with open(path, 'x', opener=lambda p, flags: os.open(p, flags, 0o600)) as f:
        for key in ('DB_PASSWORD', 'ADMIN_PASSWORD', 'SHOPPER_PASSWORD'):
            f.write(f'{key}={secrets.token_hex(16)}\n')
        if project:
            f.write(f'COMPOSE_PROJECT_NAME={project}\nPORT={port}\n')


def project_for(path):
    if path.name == 'main.env':
        return BASE
    match = re.fullmatch(r'run-([a-z0-9][a-z0-9-]{0,39})\.env', path.name)
    if not match:
        raise ValueError('Unrecognized environment file')
    name = match[1]
    record = json.loads((path.parent / (name + '.json')).read_text())
    project = record['project']
    if not re.fullmatch(POC_PROJECT + name + '-[0-9a-f]{12}', project):
        raise ValueError('Invalid project registration')
    return project


def stop_project(project):
    # Never run files from the newly checked out branch to stop the previous one.
    labels = ['--filter', 'label=com.docker.compose.project=' + project,
              '--filter', 'label=com.docker.compose.project.working_dir=' + str(Path.cwd())]
    ids = subprocess.check_output(['docker', 'ps', '-q', *labels], text=True).split()
    if ids:
        print('Stopping', project, flush=True)
        subprocess.run(['docker', 'stop', *ids], stdout=subprocess.DEVNULL, check=True)


def select(initialize=False):
    directory = store()
    env = Path('.env')
    branch = git('branch', '--show-current')
    target = None
    if branch == 'main':
        target = directory / 'main.env'
        if initialize and not target.exists():
            if env.is_file() and not env.is_symlink():
                if 'COMPOSE_PROJECT_NAME=' in env.read_text():
                    raise ValueError('Review existing .env project before adopting it as main')
                env.rename(target)
                target.chmod(0o600)
            elif not env.is_symlink():
                generate(target)
    elif re.fullmatch(PREFIX + '[a-z0-9][a-z0-9-]{0,39}', branch):
        target = directory / ('run-' + branch[len(PREFIX):] + '.env')

    previous = None
    if env.is_symlink():
        previous = env.resolve()
        if previous.parent != directory:
            raise ValueError('Refusing to overwrite an unrelated .env link')
    elif env.exists():
        raise ValueError('Refusing to replace an unmanaged .env file')

    if previous != target and previous:
        # Fail closed even if Docker is unavailable after a direct Git switch.
        env.unlink()
        stop_project(project_for(previous))
    if target is None or not target.is_file():
        if env.is_symlink():
            env.unlink()
        if initialize or branch.startswith(PREFIX) or branch == 'main':
            raise ValueError('No local environment for this branch. Switch to main or a registered run.')
        return
    expected = project_for(target)
    settings = dict(line.split('=', 1) for line in target.read_text().splitlines() if '=' in line)
    if settings.get('COMPOSE_PROJECT_NAME', BASE) != expected:
        raise ValueError('Environment project does not match this branch')
    if not env.is_symlink():
        env.symlink_to(target.relative_to(Path.cwd()))
        print(f'Selected {branch} ({expected})')


if __name__ == '__main__':
    try:
        if Path(__file__).name == 'post-checkout':
            if sys.argv[3] == '1' and Path('.git').is_dir():
                select()
        else:
            install()
            select(initialize=True)
            project = project_for(Path('.env').resolve())
            override = os.getenv('COMPOSE_PROJECT_NAME', project)
            if override != project and (project != BASE or re.match(POC_PROJECT, override)):
                raise ValueError('Unset COMPOSE_PROJECT_NAME before using this branch')
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        sys.exit(str(exc))
