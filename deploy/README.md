# Running the collector on a Google Cloud VM

Commands marked **Mac** run on your computer, and those marked **server** run on
the VM. Replace words in CAPITALS. These steps have not yet been run end to end.

SSH works only through Google's IAP tunnel. Access depends on your Google account
and SSH key, not on your IP address, so it works the same from any network.

## 0. Prerequisites (Mac)

Turn on 2-step verification for your Google account. Then install the gcloud CLI:

```
brew install --cask gcloud-cli
```

Create a gcloud configuration named `collector`. It holds the account, project and
zone, so no other command names a zone:

```
gcloud config configurations create collector
gcloud auth login
gcloud config set project PROJECT_ID
gcloud services enable compute.googleapis.com iap.googleapis.com
gcloud config set compute/zone us-east1-b
gcloud config list
```

The project needs billing turned on. Set a budget alert (Console > Billing >
Budgets & alerts). It only warns you; it does not stop spending. The external IP
may cost about $3.65 a month even though the VM is in the free tier.

## 1. Firewall (Mac)

Do this before creating the VM. New projects have a `default-allow-ssh` rule that
opens SSH to the whole internet.

These rules apply to the project's whole `default` network, so first check that
nothing else uses it:

```
gcloud compute instances list
gcloud compute firewall-rules list
```

Allow SSH from Google's tunnel only, then delete the default rules:

```
gcloud compute firewall-rules create allow-ssh-iap \
  --network=default --direction=INGRESS --allow=tcp:22 \
  --source-ranges=35.235.240.0/20
gcloud compute firewall-rules delete \
  default-allow-ssh default-allow-rdp default-allow-icmp default-allow-internal
gcloud compute firewall-rules list
```

The last command must show `allow-ssh-iap` and no other INGRESS rule.

## 2. Create the VM (Mac)

```
gcloud compute instances create collector \
  --machine-type=e2-micro \
  --image-family=ubuntu-2404-lts-amd64 --image-project=ubuntu-os-cloud \
  --boot-disk-size=30GB --boot-disk-type=pd-standard \
  --network-tier=PREMIUM --no-service-account --no-scopes
```

A warning that small disks are slow is harmless. If the zone has no capacity, set
another `us-east1` zone with `gcloud config set compute/zone` and try again. Every
later command follows it.

Do not add a disk snapshot schedule. If you use the console instead, pick
**Standard persistent disk**, since it may default to balanced.

## 3. Log in and lock down SSH

**Mac.** The first login creates an SSH key. If you give it a passphrase, step 7
saves it in Keychain:

```
gcloud compute ssh collector --tunnel-through-iap
```

**Server.** Turn off password and root logins:

```
printf 'PasswordAuthentication no\nKbdInteractiveAuthentication no\nPermitRootLogin no\n' \
  | sudo tee /etc/ssh/sshd_config.d/10-collector.conf
sudo sshd -t && sudo systemctl restart ssh
sudo sshd -T | grep -E '^(passwordauthentication|permitrootlogin)'   # both "no"
```

Keep this session open until a second one connects successfully.

**Mac.** Check that SSH straight to the external IP fails:

```
IP=$(gcloud compute instances describe collector \
  --format='get(networkInterfaces[0].accessConfigs[0].natIP)')
echo "$IP"
nc -vz -G 5 "$IP" 22
ssh -o ConnectTimeout=5 -i ~/.ssh/google_compute_engine "$IP"
```

An address must be printed, and both attempts must **time out**. "Permission
denied" or a host key question means the port is open: go back to step 1.

Straight afterwards, log in through the tunnel again. If that works, the server is
up, and it was the firewall that blocked the direct attempts.

## 4. Updates and time (server)

Install security updates automatically, with any reboot at 07:00 UTC, away from
US release times:

```
sudo apt-get update && sudo apt-get install -y unattended-upgrades python3-venv rsync git
printf 'Unattended-Upgrade::Automatic-Reboot "true";\nUnattended-Upgrade::Automatic-Reboot-Time "07:00";\n' \
  | sudo tee /etc/apt/apt.conf.d/52collector
timedatectl     # expect "Time zone: Etc/UTC" and "System clock synchronized: yes"
```

"Could not get lock" means the new server is already updating itself. Wait a few
minutes and run it again. Do not delete the lock file.

## 5. Install the collector (server)

First check that Kalshi answers this server. Expect `200`:

```
curl -sS -o /dev/null -w '%{http_code}\n' \
  https://external-api-read.kalshi.com/trade-api/v2/exchange/status
```

Run the offline tests on the server's own Python, in a separate copy. All must pass:

```
git clone https://github.com/arjun52/forecasting-desk.git ~/check
cd ~/check
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'
.venv/bin/python -m pytest -q
cd ~ && rm -rf ~/check
```

Create the service user and install the code. Root owns the code, so the collector
can't change it:

```
sudo useradd --system --home-dir /var/lib/collector --shell /usr/sbin/nologin collector
sudo git clone https://github.com/arjun52/forecasting-desk.git /opt/forecasting-desk
cd /opt/forecasting-desk
sudo python3 -m venv .venv
sudo .venv/bin/pip install -e .
sudo .venv/bin/python -m compileall -q collector
sudo cp deploy/systemd/collector.service deploy/systemd/collector.timer /etc/systemd/system/
sudo systemd-analyze verify /etc/systemd/system/collector.service /etc/systemd/system/collector.timer
sudo systemctl daemon-reload
```

## 6. Check, then start (server)

Run one tick by hand. It takes about 30 seconds:

```
sudo systemctl start collector.service
systemctl status --no-pager collector.service
```

"inactive (dead)" is right, because each run exits when it is done. `status=0` is
good, `status=1` means saved but incomplete, and `status=2` means it failed. If it
failed, run `sudo journalctl -u collector.service`.

Look at the snapshot's header:

```
newest=$(sudo find /var/lib/collector/snapshots -name '*_full*' | sort | tail -n 1)
sudo zcat "$newest" | head -n 1 | python3 -c '
import json, sys
h = json.load(sys.stdin)
for key in ("complete", "row_count", "clock_offset_seconds", "rate_limit_events", "errors"):
    print(key, h[key])
print("series", len(h["series"]))'
```

Expect `complete True`, 12 series, no rate-limit events or errors, and a clock
offset under 5 seconds. Then run a second tick in the same 15 minutes:

```
sudo find /var/lib/collector/snapshots -name '*_full*' -exec sha256sum {} +
sudo systemctl start collector.service
sudo find /var/lib/collector/snapshots -name '*_full*' -exec sha256sum {} +
```

The two lists should be the same. A second file is right only if a new 15-minute
slot began, or the first run had failed listings or books and this was the retry.

Only when both ticks are good, start the timer:

```
sudo systemctl enable --now collector.timer
```

After an hour there should be a full snapshot for each 15-minute slot.

Useful later:

```
systemctl list-timers collector.timer
sudo journalctl -u collector.service --since '1 hour ago'
sudo tail /var/lib/collector/logs/collector.log
```

To update, stop the timer, run `sudo git -C /opt/forecasting-desk pull`, repeat the
install commands from `sudo .venv/bin/pip` on, and start the timer again.

## 7. Daily backup

The server holds the only copy until this runs, and order book history can't be
downloaded again.

**Server.** Let your login read the data, then log out:

```
sudo usermod -aG collector "$USER"
```

**Mac.** Give the server the short name `collector`, reached through the tunnel.
Run this once:

```
cat >> ~/.ssh/config <<END

Host collector
  User $(whoami)
  IdentityFile ~/.ssh/google_compute_engine
  IdentitiesOnly yes
  UseKeychain yes
  ConnectTimeout 60
  ServerAliveInterval 30
  ProxyCommand $(command -v gcloud) compute start-iap-tunnel collector 22 --listen-on-stdin --configuration=collector
END
chmod 600 ~/.ssh/config
```

If your key has a passphrase, save it so that backups can run unattended:

```
ssh-add --apple-use-keychain ~/.ssh/google_compute_engine
```

Connect once to accept the host key and check that `groups` lists `collector`. Then
run the first backup from the repo folder:

```
ssh collector groups
deploy/sync_snapshots.sh collector
```

Files go to `~/kalshi-snapshot-backup`. Only new files are copied; nothing is
overwritten or deleted. It stops if there is more than 250 MB to copy.

**Mac.** Run it every day at 10:00, 14:00, 18:00 and 22:00 local time, so that an
alert repeats until the problem is fixed. If the Mac is asleep, it runs on wake. If
the Mac is off, the next run catches up. From the repo folder:

```
mkdir -p ~/Library/LaunchAgents ~/Library/Logs
cat > ~/Library/LaunchAgents/local.kalshi-backup.plist <<END
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>local.kalshi-backup</string>
  <key>ProgramArguments</key>
  <array>
    <string>$PWD/deploy/daily_backup.sh</string>
    <string>collector</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict><key>PATH</key><string>$(dirname "$(command -v gcloud)"):/usr/bin:/bin:/usr/sbin:/sbin</string></dict>
  <key>StartCalendarInterval</key>
  <array>
    <dict><key>Hour</key><integer>10</integer><key>Minute</key><integer>0</integer></dict>
    <dict><key>Hour</key><integer>14</integer><key>Minute</key><integer>0</integer></dict>
    <dict><key>Hour</key><integer>18</integer><key>Minute</key><integer>0</integer></dict>
    <dict><key>Hour</key><integer>22</integer><key>Minute</key><integer>0</integer></dict>
  </array>
  <key>StandardOutPath</key><string>$HOME/Library/Logs/kalshi-backup.log</string>
  <key>StandardErrorPath</key><string>$HOME/Library/Logs/kalshi-backup.log</string>
</dict>
</plist>
END
plutil -lint ~/Library/LaunchAgents/local.kalshi-backup.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/local.kalshi-backup.plist
```

Run it now and check the log:

```
launchctl kickstart gui/$(id -u)/local.kalshi-backup
sleep 30; tail ~/Library/Logs/kalshi-backup.log
```

Check that a failure shows a notification, using a temporary copy with a bad host.
It takes about a minute, because a failed backup is tried twice. If nothing appears,
allow notifications for Script Editor in System Settings > Notifications:

```
sed -e 's/kalshi-backup/kalshi-backup-test/g' -e 's/<string>collector</<string>no-such-host.invalid</' \
  ~/Library/LaunchAgents/local.kalshi-backup.plist > /tmp/local.kalshi-backup-test.plist
launchctl bootstrap gui/$(id -u) /tmp/local.kalshi-backup-test.plist
launchctl kickstart gui/$(id -u)/local.kalshi-backup-test
sleep 90; tail ~/Library/Logs/kalshi-backup-test.log
launchctl bootout gui/$(id -u)/local.kalshi-backup-test
rm /tmp/local.kalshi-backup-test.plist ~/Library/Logs/kalshi-backup-test.log
```

- You get a notification if a backup fails, if your Google login has expired (run
  `gcloud auth login`), or if the newest data is over an hour old, which means the
  collector may have stopped.
- Alerts only appear while this Mac is on and you are logged in to it.
- If you move the repo folder, create the job again.

**Restoring.** Stop the timer, copy the files to the server, and put back only
the ones that are missing:

```
# Mac
rsync -rt ~/kalshi-snapshot-backup/ collector:restore/
# server
sudo rsync -rt --ignore-existing --chown=collector:collector --chmod=D750,F444 \
  ~/restore/ /var/lib/collector/snapshots/
```

Then start the timer. `state/` needs no backup, because it is rebuilt.
