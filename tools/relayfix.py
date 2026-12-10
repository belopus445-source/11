# Fix the pcwork relay's stale-fetch problem: raw.githubusercontent CDN caches
# the commands file; the relay curl must append a cache buster. Writes:
#   pcwork-relay.new.cmd - fixed relay script
#   restart-relay.cmd    - swaps it in and relaunches (run once by the user)
import io, os

SRC = 'pcwork-relay.cmd'
OLD = 'curl -fsSL -o pcwork-cmds.txt "%URL%" 2>nul'
NEW = 'curl -fsSL -o pcwork-cmds.txt "%URL%?cb=%RANDOM%%RANDOM%" 2>nul'

with io.open(SRC, 'r', encoding='ascii', errors='replace') as f:
    d = f.read()

if NEW in d:
    print('relayfix: already patched')
elif OLD in d:
    d = d.replace(OLD, NEW)
    print('relayfix: patched fetch with cache buster')
else:
    print('relayfix: pattern not found - writing copy unchanged')

# strip the self-minimizing restart guard so a manual relaunch stays visible once
with io.open('pcwork-relay.new.cmd', 'w', encoding='ascii', newline='') as f:
    f.write(d)

with io.open('restart-relay.cmd', 'w', encoding='ascii', newline='') as f:
    f.write('@echo off\r\n')
    f.write('copy /y pcwork-relay.new.cmd pcwork-relay.cmd >nul\r\n')
    f.write('echo relay updated - starting\r\n')
    f.write('start "" pcwork-relay.cmd\r\n')

print('relayfix: wrote pcwork-relay.new.cmd + restart-relay.cmd')
