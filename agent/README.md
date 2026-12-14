# HRMS Attendance Agent

Connects an eSSL / ZKTeco attendance terminal to HRMS.

The terminal sits on the office LAN with no fixed public address, so the HRMS
server cannot dial it. This agent runs on a PC in the same office, reads the
punch log off the terminal over the local network, and posts it out to HRMS
over HTTPS. Every connection is outbound — **no static IP, no port forward
and no firewall rule is needed.**

It replaces eSSL's eTimeTrack Lite. Do not run both against the same terminal
with "clear log after download" enabled on each, or they will take punches
from one another.

## What it needs

- A Windows (or Linux) PC on the same network as the terminal, left switched on.
- Python 3.9 or newer.
- The terminal reachable from that PC — test with `ping <terminal-ip>`.

## Install

Copy this whole folder to `C:\hrms-agent` on that PC, then right-click
**`install.bat`** and choose **Run as administrator**.

It creates the virtual environment, installs the dependencies, opens
`agent.ini` for the key, checks both the server and the terminal, and then
registers the agent to start at every boot. It refuses to install if the
check fails, so a bad key or an unreachable terminal is caught there and then.

Run `install.bat` again any time to re-check and re-register — it is safe to
repeat. `uninstall.bat`, also as administrator, stops it and takes it out of
startup.

## Set up the device in HRMS

1. Add the terminal in HRMS under the biometric devices screen: its name, LAN
   IP, port (`4370` unless it was changed) and comms password (`0` unless one
   was set on the terminal).
2. Set each employee's **device user id** to the enrolment number used on the
   terminal. Punches from an id no employee carries are reported back in the
   agent's log as unmatched and are not lost — set the id and they match on
   the next run.
3. Mint the agent key. There is no button for this yet, so call the API with
   an admin token:

   ```bash
   # log in
   curl -s -X POST https://hrm.spectrasaas.in/api/auth/login \
     -H 'Content-Type: application/json' \
     -d '{"email":"admin@hrms.com","password":"..."}'

   # mint the key for device 1, using the access_token from above
   curl -s -X POST https://hrm.spectrasaas.in/api/devices/1/agent-key \
     -H 'Authorization: Bearer <access_token>'
   ```

   The key comes back **once** and is never shown again — only its hash is
   stored. Paste it into `agent.ini` straight away. Minting a second key
   retires the first, which is also how you revoke one.

## Configure

Edit `agent.ini`:

```ini
[hrms]
server_url = https://hrm.spectrasaas.in/api
agent_key  = hrmsagt_1_xxxxxxxxxxxxxxxxxxxxxxxx
```

Nothing else is configured here. The terminal's address, port, password,
polling interval and whether to clear the log all come from HRMS, so they can
be changed centrally without touching this PC.

Treat `agent.ini` as a password file — anyone holding that key can post
attendance for this device.

## Run

```bat
venv\Scripts\python hrms_agent.py --test    # check both ends, change nothing
venv\Scripts\python hrms_agent.py --once    # one cycle, then stop
venv\Scripts\python hrms_agent.py           # normal: loop forever
```

Start with `--test`. It proves the server accepts the key and the terminal
answers, and prints the terminal's serial number and record count.

## Keep it running

`install.bat` has already taken care of this. It registers a Windows scheduled
task, **HRMS Attendance Agent**, that runs at startup as `SYSTEM` — so the
agent comes back after a power cut or a reboot, and keeps running when the
person at that PC logs out. There is no window to leave open and nobody has to
log in.

To see it: Task Scheduler → Task Scheduler Library → **HRMS Attendance Agent**.

```bat
schtasks /query /tn "HRMS Attendance Agent"   :: is it registered
schtasks /end   /tn "HRMS Attendance Agent"   :: stop it for now
schtasks /run   /tn "HRMS Attendance Agent"   :: start it again
```

The surest check that it is alive is HRMS itself — the device screen shows
when the agent was last heard from, and its last error if there was one.

## Logs

`hrms-agent.log` next to the script, rotated at 2 MB, five kept. Failures are
also sent to HRMS and show against the device as its last error, so the
office PC does not have to be inspected to find out something is wrong.

## When something is wrong

| What you see | What it means |
| --- | --- |
| `rejected the agent key` | The key is wrong, or a newer one was minted. Mint again and re-paste. |
| `Could not reach <ip>:4370` | The terminal is off, on a different IP, or blocked between it and this PC. `ping` it. |
| `No employee carries device id N` | Nobody in HRMS has that enrolment number. Set it on the employee. |
| `Could not reach the server` | This PC has no internet, or HRMS is down. It retries on its own, backing off to 30 minutes. |

Nothing is lost to a retry: HRMS keys each punch to the device, the user and
the timestamp, so sending the same batch twice stores it once.
