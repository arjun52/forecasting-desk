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
install commands from `sudo .venv/bin/pip` on, and start the timer again. For the
stage 3 update (records and hash lists), follow section 9 instead.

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

Also put back the published hash lists, from your clone of the hash repo (section 9d;
clone it as shown there if this Mac has none). Without them, the server lists every
restored file again, and if the hash repo already has a list for that day, the publisher
refuses from then on. If publishing was never set up (section 8), skip this.

```
# Mac
git -C ~/hash-lists pull
rsync -rt --include '*.sha256' --exclude '*' ~/hash-lists/ collector:restore-hashes/
# server
sudo install -d -o collector -g collector -m 750 /var/lib/collector/hashes
sudo rsync -rt --ignore-existing --chown=collector:collector --chmod=F444 \
  ~/restore-hashes/ /var/lib/collector/hashes/
for f in ~/restore-hashes/*.sha256; do sudo cmp -s "$f" "/var/lib/collector/hashes/${f##*/}" || echo "DIFFERS: ${f##*/}"; done
```

The loop must print nothing. A `DIFFERS` line means the rebuilt server wrote that day's
list before the restore. Move its copy aside and put the published one in its place,
replacing `DAY` with the date shown:

```
sudo mv /var/lib/collector/hashes/DAY.sha256 ~/DAY.sha256.before-restore
sudo install -o collector -g collector -m 444 ~/restore-hashes/DAY.sha256 /var/lib/collector/hashes/
```

Then start the timer. `state/` needs no backup, because it is rebuilt.

After restoring files with older names, also delete `/var/lib/collector/state/records.json`
before starting the timer. The lifecycle and gap steps then check every snapshot again,
including the restored ones. Nothing is written twice.

## 8. Publish the hash lists

From stage 3 on, the first tick of each UTC day writes yesterday's list to
`/var/lib/collector/hashes/YYYY-MM-DD.sha256`. A separate user, `hashpub`, copies new
lists into a clone of a public GitHub repo and pushes them every hour. That user holds
the only key that can push, and the collector can't read it. The key can push to the
hash repo only, never to this code repo.

Lists build up safely in `/var/lib/collector/hashes/` until this section is done, so it
can come before or after section 9.

### 8a. Create the hash repo (GitHub)

Create a **public** repository, for example `forecasting-desk-hashes`, with "Add a
README file" ticked. Suggested README text:

```
# Hash lists for forecasting-desk

One file per UTC day, YYYY-MM-DD.sha256, pushed by the collector's server. Each line
is the SHA-256 hash of one privately kept data file and its path, in the format of
sha256sum -c. The data itself is not published.

A hash here shows that the file existed, unchanged, when GitHub received the push
that added it. Commit dates can be set by anyone, so the push time is what counts.
Lists are only ever added. Force pushes and deletion of main are blocked.
```

Then, in the repo's **Settings > Rules > Rulesets > New ruleset > New branch ruleset**:
name it `protect main`, set Enforcement status to **Active**, add the target **Include
default branch**, and tick **Restrict deletions** and **Block force pushes**. Leave the
bypass list empty and create it.

Make any edits on GitHub now, before 8b. Any commit made on GitHub later stops the
publisher until you follow "If the publisher refuses" below.

### 8b. Publisher user and deploy key (server)

In these commands, replace `HASH-REPO` with the repo's name. Start in `/`, because
`hashpub` can't read your home folder:

```
cd /
sudo useradd --system --home-dir /var/lib/hashpub --create-home --shell /usr/sbin/nologin hashpub
sudo chmod 700 /var/lib/hashpub
sudo -u hashpub mkdir -m 700 /var/lib/hashpub/.ssh
sudo -u hashpub ssh-keygen -t ed25519 -N '' -C hash-publisher -f /var/lib/hashpub/.ssh/hash_deploy_key
sudo cat /var/lib/hashpub/.ssh/hash_deploy_key.pub
```

On GitHub, in the **hash repo** (not this one): **Settings > Deploy keys > Add deploy
key**, title `collector server`, paste the line printed above, tick **Allow write
access**, and add it.

Pin GitHub's host key, then compare its fingerprint with the **ED25519** line on
GitHub's page "GitHub's SSH key fingerprints". Stop if they differ:

```
ssh-keyscan -t ed25519 github.com 2>/dev/null | sudo -u hashpub tee /var/lib/hashpub/.ssh/known_hosts_github
sudo -u hashpub ssh-keygen -lf /var/lib/hashpub/.ssh/known_hosts_github
```

Check that the key reaches the hash repo, and only it:

```
SSH_CMD='ssh -i /var/lib/hashpub/.ssh/hash_deploy_key -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes -o UserKnownHostsFile=/var/lib/hashpub/.ssh/known_hosts_github'
sudo -u hashpub -H $SSH_CMD -T git@github.com
```

Expect `Hi arjun52/HASH-REPO! You've successfully authenticated, but GitHub does not
provide shell access.` It exits with status 1, which is normal. The repo named must be
the hash repo.

Clone it, and save the SSH command in the clone, so the service and any `git` command
you run as `hashpub` use the key and the pinned host key:

```
sudo -u hashpub -H git -c core.sshCommand="$SSH_CMD" clone git@github.com:arjun52/HASH-REPO.git /var/lib/hashpub/hash-repo
sudo -u hashpub -H git -C /var/lib/hashpub/hash-repo config core.sshCommand "$SSH_CMD"
sudo -u hashpub -H git -C /var/lib/hashpub/hash-repo status
```

The last command must say `On branch main` and `nothing to commit, working tree clean`.

### 8c. Turn on publishing (server, after 8b and section 9)

```
sudo cp /opt/forecasting-desk/deploy/systemd/publish-hashes.service /opt/forecasting-desk/deploy/systemd/publish-hashes.timer /etc/systemd/system/
sudo systemd-analyze verify /etc/systemd/system/publish-hashes.service /etc/systemd/system/publish-hashes.timer
sudo systemctl daemon-reload
sudo systemctl start publish-hashes.service
sudo journalctl -u publish-hashes.service -n 20 --no-pager
```

Expect `Committed N new list(s): ...` and `Pushed ... to GitHub.` On GitHub, the lists
must be there, with `hash-publisher` as the author. Then:

```
sudo systemctl enable --now publish-hashes.timer
systemctl list-timers publish-hashes.timer
```

On the Mac, check the ruleset. The output must include `deletion` and `non_fast_forward`:

```
gh api repos/arjun52/HASH-REPO/rules/branches/main
```

### If the publisher refuses

The publisher pushes only when GitHub's `main` contains nothing the clone doesn't. Any
commit made on GitHub, such as a README edit on the website or a merged pull request,
breaks that. So does rewritten history. The publisher then refuses every hour, and the
journal says `REFUSED: GitHub's main has commits this clone doesn't`. Nothing is lost:
lists keep building up in `/var/lib/collector/hashes/`. Only the proof is delayed.

First see what changed on GitHub:

```
cd /
sudo -u hashpub -H git -C /var/lib/hashpub/hash-repo fetch origin
sudo -u hashpub -H git -C /var/lib/hashpub/hash-repo log --stat HEAD..origin/main
```

**If no `.sha256` file was changed or deleted**, reset the clone to GitHub's version.
This drops only unpushed commits, and the publisher copies those lists again from the
collector's folder:

```
sudo -u hashpub -H git -C /var/lib/hashpub/hash-repo reset --hard origin/main
sudo systemctl start publish-hashes.service
sudo journalctl -u publish-hashes.service -n 5 --no-pager
```

**If a list was changed or deleted**, reset, then revert that commit. The revert puts
the original back in a new commit, and the history keeps both the edit and its revert.
Replace `COMMIT` with the commit shown by `git log` above:

```
sudo -u hashpub -H git -C /var/lib/hashpub/hash-repo reset --hard origin/main
sudo -u hashpub -H git -c user.name=hash-publisher -c user.email=hash-publisher@example.invalid -C /var/lib/hashpub/hash-repo revert --no-edit COMMIT
sudo bash -c 'for f in /var/lib/hashpub/hash-repo/*.sha256; do cmp "$f" "/var/lib/collector/hashes/${f##*/}" || echo "DIFFERS: $f"; done'
sudo systemctl start publish-hashes.service
sudo journalctl -u publish-hashes.service -n 5 --no-pager
```

The `cmp` loop must print nothing before you start the service.

**If it says the clone has uncommitted changes or untracked files**, a run was most
likely killed outright (systemd's last resort after a timeout) between copying a list
in and committing it. A run that fails, or is stopped the normal way, takes the copied
lists out again by itself. Look first:

```
cd /
sudo -u hashpub -H git -C /var/lib/hashpub/hash-repo status --short
```

Go on only if every line is a `.sha256` file marked `A` or `??`. Unstage them and see
what would be removed:

```
sudo -u hashpub -H git -C /var/lib/hashpub/hash-repo reset --quiet
sudo -u hashpub -H git -C /var/lib/hashpub/hash-repo clean -n -- '*.sha256'
```

If every file listed is also in `/var/lib/collector/hashes/`, remove them and run the
publisher, which copies them in again:

```
sudo -u hashpub -H git -C /var/lib/hashpub/hash-repo clean -f -- '*.sha256'
sudo systemctl start publish-hashes.service
sudo journalctl -u publish-hashes.service -n 5 --no-pager
```

If git says `index.lock` exists, check that `systemctl is-active publish-hashes.service`
says `inactive`, then remove the lock left by the killed run with
`sudo -u hashpub rm /var/lib/hashpub/hash-repo/.git/index.lock`. If `status` shows
anything else, such as a changed or deleted list, find out what changed it first.

The publisher also refuses if a list in the clone differs from the collector's copy
(`REFUSED: ... differs from the collector's copy`); if the collector's copy is damaged,
see the next section. Don't edit files in the clone by hand.

### If a hash list is damaged

If a list in `/var/lib/collector/hashes/` can't be read, for example after a disk
error, the collector writes no new list until it's put back, so the Mac's backup job
alerts that yesterday's list is missing, and the publisher refuses because the list
differs from its published copy. The collector's log names the list:

```
cd /
sudo grep 'cannot read' /var/lib/collector/logs/collector.log | tail -1
```

It says `cannot read DAY.sha256; no new list is written until it is put back from the
hash repo`. Move the damaged list aside and put the published copy back, replacing
`DAY` with the date shown:

```
sudo mv /var/lib/collector/hashes/DAY.sha256 ~/DAY.sha256.damaged
sudo install -o collector -g collector -m 444 /var/lib/hashpub/hash-repo/DAY.sha256 /var/lib/collector/hashes/
sudo cmp /var/lib/hashpub/hash-repo/DAY.sha256 /var/lib/collector/hashes/DAY.sha256
```

The next tick writes yesterday's list, which covers every file not listed yet; days
missed in between get no list of their own. If the damaged list was never published,
there is no copy to put back: moving it aside is enough, and the next list covers its
files again.

## 9. Update to stage 3 (records and hash lists)

Do this only after the Thursday 13:34 UTC end of the jobless-claims burst window, and
once that burst and the next backup have been checked.

### 9a. Check on a copy first (server)

The timer keeps running the installed version meanwhile. Lifecycle and gap records
are permanent once written, so look at what the new code writes from a copy of the
data first. Do this away from any market close:

```
git clone https://github.com/arjun52/forecasting-desk.git ~/stage3
cd ~/stage3
python3 -m venv .venv
.venv/bin/pip install -q -e '.[dev]'
.venv/bin/python -m pytest -q
mkdir -p ~/s3check/snapshots
rsync -rt --exclude '.tmp-*' /var/lib/collector/snapshots/ ~/s3check/snapshots/
nice -n 19 .venv/bin/python -m collector --data-dir ~/s3check records
.venv/bin/python -m collector --data-dir ~/s3check gaps --days 30
.venv/bin/python -m collector --data-dir ~/s3check verify
```

`records` prints its counts once it has caught up. On a long history that can take
several minutes, because it works only up to second 50 of each minute, as a tick does. If
a step fails, it says which, and which steps aren't caught up.

Every lifecycle record, one per line:

```
.venv/bin/python -c 'import sys, pathlib; from collector import storage, lifecycle
for p in sorted(pathlib.Path(sys.argv[1]).glob("*.gz")):
    for r in list(storage.read_records(p))[1:]: print(lifecycle.describe(r))' ~/s3check/snapshots/lifecycle
wc -l ~/s3check/hashes/*.sha256
```

What to expect:

- `records` lists the new lifecycle, gap and hash list files.
- The lifecycle records include closes and settlements from before stage 3. The Dec 31
  jobless claims close is bracketed by one-minute bursts.
- `gaps` shows every real gap since Dec 29. If you ran `records` more than 15 minutes
  after copying, it also shows one `collector_not_running` gap from where the copy ends.
  That gap exists only in the copy.
- The list covers every file up to yesterday, and `verify` ends with `Result: OK`.

When you're satisfied, delete the copy:

```
cd ~ && rm -rf ~/s3check ~/stage3
```

### 9b. Update the server

First check that no market closes in the next 45 minutes:

```
python3 -c '
import json, datetime as d
now = d.datetime.now(d.timezone.utc)
s = json.load(open("/var/lib/collector/state/open_events.json"))
soon = sorted((t, e) for e, i in s["events"].items() for t in i["close_times"]
              if now - d.timedelta(minutes=10) <= d.datetime.fromisoformat(t.replace("Z", "+00:00")) <= now + d.timedelta(minutes=45))
print(soon or "no closes in the next 45 minutes")'
```

Save the installed commit, for rollback, and the checksum of every snapshot:

```
git -C /opt/forecasting-desk rev-parse HEAD | tee ~/stage2-commit
find /var/lib/collector/snapshots -type f -name '*.gz' -exec sha256sum {} + > ~/before.sha256
wc -l ~/before.sha256
```

Right after a :00, :15, :30 or :45 full pass, once `systemctl is-active collector.service`
says `inactive`, stop the timer and update:

```
sudo systemctl stop collector.timer
sudo git -C /opt/forecasting-desk pull
cd /opt/forecasting-desk
sudo .venv/bin/pip install -q -e .
sudo .venv/bin/python -m compileall -q collector
sudo systemctl start collector.service
systemctl status --no-pager collector.service
sudo systemctl start collector.timer
```

The manual tick also runs the record steps for every earlier snapshot. Then check:

```
cd /opt/forecasting-desk
.venv/bin/python -m collector --data-dir /var/lib/collector verify
.venv/bin/python -m collector --data-dir /var/lib/collector gaps --days 30
sha256sum -c --quiet ~/before.sha256 && echo "all earlier snapshots unchanged"
ls /var/lib/collector/hashes/ /var/lib/collector/snapshots/gaps/
ls /var/lib/collector/snapshots/lifecycle | wc -l
```

`verify` must end with `Result: OK` and the `sha256sum` line must print `all earlier
snapshots unchanged`. If the tick ran out of time, `gaps` shows how far the records
have got; the next ticks finish them.

### 9c. Roll back to stage 2, if needed

```
sudo systemctl stop collector.timer
systemctl is-active collector.service       # repeat until "inactive"
sudo systemctl disable --now publish-hashes.timer   # only if 8c was done
sudo git -C /opt/forecasting-desk checkout --detach "$(cat ~/stage2-commit)"
cd /opt/forecasting-desk
sudo .venv/bin/pip install -q -e .
sudo .venv/bin/python -m compileall -q collector
sudo systemctl start collector.service
systemctl status --no-pager collector.service
sudo systemctl start collector.timer
```

Leave `snapshots/lifecycle/`, `snapshots/gaps/`, `hashes/` and `state/records.json` in
place. They are permanent records, and the stage 2 code ignores them: it only reads
snapshot files in date folders, and `state/open_events.json`. On the Mac, if 9d was
done, put back the earlier backup script so the hash list alert stops:

```
git restore --source="$(cat ~/mac-stage2-commit)" deploy/daily_backup.sh
```

To go forward again later: `sudo git -C /opt/forecasting-desk checkout main`, then
9b from `sudo git -C /opt/forecasting-desk pull`. The records carry on from where they
stopped.

### 9d. The Mac, after 9b

The backup job runs `deploy/daily_backup.sh` from your main checkout. Once you pull, it
also checks that yesterday's hash list is on the server, so **don't pull before 9b is
done**, or it alerts. From the main checkout:

```
git rev-parse HEAD | tee ~/mac-stage2-commit
git pull
```

Once 8c is done, keep a clone of the public lists outside the repo, and check the
backup against them after a backup has run:

```
git clone https://github.com/arjun52/HASH-REPO.git ~/hash-lists
git -C ~/hash-lists pull
.venv/bin/python -m collector verify --snapshots-dir ~/kalshi-snapshot-backup --lists ~/hash-lists
```

It must end with `Result: OK`. Files from today aren't listed yet; that's expected.
Run it after the 10 PM ET backup, or the next day: yesterday's list covers files up to
midnight UTC, and the backups earlier that evening don't have the last of them yet, so
verify would report those as `MISSING`.
