"""Portable CLI launch templates. No private installation or service credentials needed."""
import json
import os
from pathlib import Path

ROOT = Path.home()
CFG = ROOT / '.config' / 'dsh-astra-hub'
SKILLS = {}
PROVIDERS = {
    'astra': ('OPENAI_API_KEY', 'https://api.openai.com/v1'),
    'claude': ('ANTHROPIC_API_KEY', 'https://api.anthropic.com'),
}
PRESETS = {'astra': ('astra', 'gpt-5'), 'opus': ('claude', 'claude-sonnet-4-6')}


def get_key(source, name):
    # Upstream provider credentials are intentionally not imported. A custom
    # connection is configured via the native management view on first use.
    return None


def config(preset, auth=False):
    if auth:
        raise ValueError('Use cli_settings.launch for authenticated calls')
    group, model = PRESETS[preset]
    url = PROVIDERS[group][1]
    env = {k: os.environ[k] for k in ('HOME', 'PATH', 'LANG', 'HTTP_PROXY', 'HTTPS_PROXY',
           'NO_PROXY', 'http_proxy', 'https_proxy', 'no_proxy','SSL_CERT_FILE') if k in os.environ}
    engine = 'codex' if group == 'astra' else 'claude'
    directory = CFG / engine
    if directory.resolve() != directory:
        raise ValueError('CLI home must not be a symlink')
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    if engine == 'codex':
        env.update(CODEX_HOME=str(directory), HUB_API_KEY='offline-placeholder')
        cmd = ['codex', '-m', model, '-c', 'model_provider="hub_astra"']
        for key, value in {'name':'astra', 'env_key':'HUB_API_KEY', 'wire_api':'responses',
                           'base_url':url, 'supports_websockets':False}.items():
            cmd.extend(['-c', f'model_providers.hub_astra.{key}='+json.dumps(value)])
    else:
        cmd = ['claude', '--setting-sources', 'user', '--strict-mcp-config',
               '--mcp-config', '{"mcpServers":{}}', '--model', model, '--permission-mode', 'default']
        env.update(CLAUDE_CONFIG_DIR=str(directory), ANTHROPIC_MODEL=model,
                   ANTHROPIC_BASE_URL=url, ANTHROPIC_AUTH_TOKEN='offline-placeholder')
        for tier in ('OPUS', 'SONNET', 'HAIKU'):
            env[f'ANTHROPIC_DEFAULT_{tier}_MODEL'] = model
    return cmd, env
