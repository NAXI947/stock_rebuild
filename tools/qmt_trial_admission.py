"""Read the running production worker's published entry decision for one symbol."""
import json
import os
import re
import sys

from modules.strategy_hermes.stage2.entry_admission import read_states
from modules.strategy_hermes.stage2.postgres import PostgresLedger
from modules.strategy_hermes.stage2.settings import Settings


def main(symbol):
    if not re.fullmatch(r'[0-9]{6}[.](SH|SZ)',symbol):
        raise ValueError('invalid symbol')
    ledger=PostgresLedger(Settings.from_values(os.environ),'LIVE')
    if os.environ['APP_ENV']!='production':
        raise ValueError('production catalog required')
    with ledger._connect() as conn, conn.transaction():
        conn.execute('set transaction read only')
        state=read_states(conn,ledger.ns,[symbol])[symbol]
        print(json.dumps(dict(state,symbol=symbol),ensure_ascii=False))


if __name__=='__main__':
    try:
        main(sys.argv[1])
    except Exception as exc:
        sys.exit('Product admission query failed: '+type(exc).__name__)
