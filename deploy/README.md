# Running the collector on a Google Cloud VM

Commands marked **Mac** run on your computer, and those marked **server** run on
the VM. Replace words in CAPITALS. These steps have not yet been run end to end.

## 1. Create the VM (Mac)

First set a billing budget alert (Console > Billing > Budgets & alerts). The
external IP may cost about $3.65 a month even though the VM is in the free tier.

```
gcloud compute instances create collector \
  --zone=us-east1-b --machine-type=e2-micro \
  --image-family=ubuntu-2404-lts-amd64 --image-project=ubuntu-os-cloud \
  --boot-disk-size=30GB --boot-disk-type=pd-standard \
  --network-tier=PREMIUM --no-service-account --no-scopes
```

Do not add a disk snapshot schedule. If you use the console instead, pick
**Standard persistent disk**, since it may default to balanced.

## 2. Firewall and SSH

**Mac.** Allow SSH only, and only from your IP address. This changes the
project's `default` network, so check that nothing else in the project uses it.

```
gcloud compute firewall-rules update default-allow-ssh --source-ranges=YOUR_IP/32
gcloud compute firewall-rules delete default-allow-rdp default-allow-icmp default-allow-internal
```

If your IP changes, run the first command again with the new one.

Connect with `gcloud compute ssh collector --zone=us-east1-b`. This creates an
SSH key the first time.

**Server.** Turn off password and root logins:

```
printf 'PasswordAuthentication no\nKbdInteractiveAuthentication no\nPermitRootLogin no\n' \
  | sudo tee /etc/ssh/sshd_config.d/10-collector.conf
sudo sshd -t && sudo systemctl restart ssh
sudo sshd -T | grep -E '^(passwordauthentication|permitrootlogin)'   # both "no"
```

Keep this session open until a second one connects successfully.

## 3. Updates and time (server)

Install security updates automatically, with any reboot at 07:00 UTC, away from
US release times:

```
sudo apt-get update && sudo apt-get install -y unattended-upgrades python3-venv rsync git
printf 'Unattended-Upgrade::Automatic-Reboot "true";\nUnattended-Upgrade::Automatic-Reboot-Time "07:00";\n' \
  | sudo tee /etc/apt/apt.conf.d/52collector
timedatectl     # expect "Time zone: Etc/UTC" and "System clock synchronized: yes"
```

## 4. Install the collector

**Server.** Create the service user and the code folder:

```
sudo useradd --system --home-dir /var/lib/collector --shell /usr/sbin/nologin collector
sudo mkdir -p /opt/forecasting-desk
```

Get the code. Once the repo is public:

```
sudo git clone https://github.com/OWNER/REPO.git /opt/forecasting-desk
```

Until then, send the committed code from the repo folder on the **Mac**:

```
git archive HEAD | gcloud compute ssh collector --zone=us-east1-b \
  --command='sudo tar -x -C /opt/forecasting-desk'
```

**Server.** Install it. The code stays owned by root, so the collector can't
change it:

```
cd /opt/forecasting-desk
sudo python3 -m venv .venv
sudo .venv/bin/pip install -e .
sudo .venv/bin/python -m compileall -q collector
sudo cp deploy/systemd/collector.service deploy/systemd/collector.timer /etc/systemd/system/
sudo systemd-analyze verify /etc/systemd/system/collector.service /etc/systemd/system/collector.timer
sudo systemctl daemon-reload
```

## 5. Check, then start (server)

```
sudo systemctl start collector.service      # one tick; takes about 30 seconds
systemctl status collector.service          # "inactive (dead)" with status=0 is right
sudo find /var/lib/collector/snapshots -name '*_full*' -exec sha256sum {} +
sudo systemctl start collector.service      # if in the same 15 minutes: no new file
sudo find /var/lib/collector/snapshots -name '*_full*' -exec sha256sum {} +

sudo systemctl enable --now collector.timer
```

After an hour there should be a full snapshot for each 15-minute slot.

Useful later:

```
systemctl list-timers collector.timer
journalctl -u collector.service --since '1 hour ago'
sudo tail /var/lib/collector/logs/collector.log
```

To update, stop the timer, get the new code as in step 4, repeat the install
commands, and start the timer again. With a clone, use
`sudo git -C /opt/forecasting-desk pull` to get the code.

## 6. Weekly backup

**Server.** Let your login read the data, then log out and back in:

```
sudo usermod -aG collector "$USER"
```

**Mac.** Find the server's current address, which can change after a stop:

```
gcloud compute instances describe collector --zone=us-east1-b \
  --format='get(networkInterfaces[0].accessConfigs[0].natIP)'
```

`gcloud` keeps its key in `~/.ssh/google_compute_engine`. Load it, then sync:

```
ssh-add ~/.ssh/google_compute_engine
deploy/sync_snapshots.sh USER@ADDRESS
```

Files go to `~/kalshi-snapshot-backup`. Only new files are copied; nothing is
overwritten or deleted. It stops if there is more than 250 MB to copy. Check that
the newest file it prints is recent: if not, the collector has stopped.

**Restoring.** Stop the timer, copy the files to the server, and put back only
the ones that are missing:

```
# Mac
rsync -rt ~/kalshi-snapshot-backup/ USER@ADDRESS:restore/
# server
sudo rsync -rt --ignore-existing --chown=collector:collector --chmod=D750,F444 \
  ~/restore/ /var/lib/collector/snapshots/
```

Then start the timer. `state/` needs no backup, because it is rebuilt.
