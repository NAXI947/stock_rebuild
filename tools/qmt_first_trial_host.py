#!/usr/bin/env python3
"""Operate the dedicated first-trial service without switching the simulation worker."""
import json
from pathlib import Path
import subprocess
import sys

STATE=Path('/var/lib/hermes-qmt-first-trial')
NAME='qmt-first-trial-pump'
REPO=Path(__file__).resolve().parents[1]


def main():
    action,*arguments=sys.argv[1:]
    if action not in ('status','register','start-watch','release','issue','cancel','product'):
        raise ValueError('unknown first-trial operation')
    def eligibility(symbol):
        return subprocess.check_output(['docker','exec','-i','stock-v4-worker','python','-',symbol],
              input=(REPO/'tools/qmt_trial_admission.py').read_bytes(),stderr=subprocess.DEVNULL)
    if action=='product':
        print(eligibility(arguments[0]).decode().strip())
        return
    runtime=json.loads((STATE/'runtime.json').read_text())
    run=['docker','run','--read-only','--cap-drop=ALL','--security-opt','no-new-privileges',
         '--user','10001:'+str(runtime['sftp_gid']),'--network','qmt-first-trial',
         '--env-file',str(STATE/'client.env'),'-e','PYTHONDONTWRITEBYTECODE=1',
         '-v',str(REPO)+':/app:ro','-w','/app',
         '-v','/srv/hermes-qmt-bridge/prod/live/first-trial:/queue']
    def registered():
        record=subprocess.check_output(run+['--rm',runtime['image'],'python','-B','-m','qmt_bridge.first_trial','status'])
        if record.startswith(b'UNREGISTERED'):
            raise ValueError('register the reviewed opening snapshot before starting')
        return json.loads(record)
    if action=='start-watch':
        registered()
        seen=subprocess.run(['docker','inspect','-f','{{.State.Running}}',NAME],
                            capture_output=True,text=True)
        if seen.returncode==0:
            if seen.stdout.strip()!='true':subprocess.run(['docker','start',NAME],check=True)
            print('Watch container:',NAME)
            return
        run+=['-d','--restart','unless-stopped','--name',NAME]
    else:run+=['--rm','-i']
    cmd=run+[runtime['image'],'python','-B','-m','qmt_bridge.first_trial',
             'watch' if action=='start-watch' else action]
    info=None
    if action=='register':
        info=sys.stdin.buffer.read(262145)
        if len(info)>262144 or not info.strip(): raise ValueError('expected reviewed manifest on standard input')
        cmd+=['--manifest','/dev/stdin']
    elif action=='issue':
        # The issuing CLI compares the decision's symbol to its immutable database registration.
        terms=registered()['intent']
        if terms['side']=='BUY':
            info=eligibility(terms['symbol'])
            cmd+=['--admission-stdin']
    subprocess.run(cmd+arguments,input=info,check=True)


if __name__=='__main__':
    main()
