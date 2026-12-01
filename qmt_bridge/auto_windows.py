"""Local Windows model renderer for hermes-auto (external-config-driven ETF whitelist)."""
import argparse
import getpass
import os
from pathlib import Path
import secrets

from .protocol import SYMBOL, dump, load, require


def render_auto_model(base, account, port, whitelist_config, *, session=None, token_value=None):
    """Render ``QMT_HERMES_AUTO.py`` reading allowed ETFs from ``whitelist_config``."""
    require(account.isascii() and account.isdigit(), 'selected broker account required')
    base = Path(base)
    base.mkdir(parents=True, exist_ok=True)
    whitelist_path = str(Path(whitelist_config).resolve())

    session_file = base / 'auto-model-session.json'
    if session_file.exists():
        cfg = load(session_file.read_bytes())
        require((account, port) == (cfg['broker_account'], cfg['port']), 'existing auto session differs')
    else:
        cfg = dict(
            broker_account=account,
            port=port,
            native_mode='broker_live',
            session=session or secrets.token_hex(12),
            token=token_value or secrets.token_hex(32),
            whitelist_config=whitelist_path,
        )
        with session_file.open('xb') as fp:
            fp.write(dump(cfg))

    source = Path(__file__).with_name('embedded_native.py').read_text('ascii')
    replacements = [
        ('ACCOUNT', "''", account),
        ('WHITELIST_CONFIG', "''", whitelist_path),
        ('BASE', "''", f'http://127.0.0.1:{port}'),
        ('TOKEN', "''", cfg['token']),
        ('SESSION', "''", cfg['session']),
        ('MODE', "''", 'broker_live'),
    ]
    for key, empty, value in replacements:
        old = f'{key} = {empty}\n'
        require(source.count(old) == 1, f'unexpected strategy template for {key}')
        source = source.replace(old, f'{key} = {value!r}\n')

    target = base / 'QMT_HERMES_AUTO.py'
    target.write_bytes(source.encode('gbk'))
    return target


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='action', required=True)
    render_p = sub.add_parser('render', help='render QMT_HERMES_AUTO.py with external whitelist config')
    render_p.add_argument('--base', type=Path,
                          default=Path(os.environ.get('LOCALAPPDATA', '.')) / 'HermesQmtBridge/hermes-auto')
    render_p.add_argument('--whitelist-config', type=Path, required=True)
    render_p.add_argument('--port', type=int, default=51792)
    args = parser.parse_args()
    if args.action == 'render':
        data = load(args.whitelist_config.read_bytes())
        codes = data.get('allowed_etfs', [])
        require(isinstance(codes, list) and codes and all(SYMBOL.fullmatch(s) for s in codes),
                'whitelist config must contain valid allowed_etfs')
        account = getpass.getpass('QMT broker account (local only): ').strip()
        target = render_auto_model(args.base, account, args.port, args.whitelist_config)
        print('QMT auto model source (private):', target)


if __name__ == '__main__':
    main()
