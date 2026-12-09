# OpenHangar on a Raspberry Pi

This guide takes you from a blank SD card to a working OpenHangar
installation that anyone on your home or club network can reach with a
browser. It makes all the technical decisions for you so you can focus on
flying.

Once you're up and running, the [self-hosting guide](self-hosting.md)
covers every available option: HTTPS, email notifications, aviation map
overlay, backups, upgrades, multi-tenant use, and more.

---

## What you will need

### Hardware

| Item | Recommendation |
|---|---|
| Raspberry Pi | **Pi 4 (4 GB RAM)** — Pi 3B+ works but is slower; Pi 5 is great too |
| Power supply | Official Raspberry Pi USB-C adapter — cheap adapters cause random crashes |
| SD card | **32 GB, Class 10 / A1 or better** (SanDisk Endurance, Samsung PRO Endurance, …) |
| Network cable | Any standard Ethernet cable — more reliable than Wi-Fi for a server |
| Computer | Windows, Mac, or Linux — used only during the initial setup |

### Software (on your computer)

**Raspberry Pi Imager** — the official tool for writing the OS to the SD
card. Download it free from
[raspberrypi.com/software](https://www.raspberrypi.com/software/).

---

## Step 1 — Write Raspberry Pi OS to the SD card

1. Insert the SD card into your computer.
2. Open **Raspberry Pi Imager**.
3. **Choose Device** → your Pi model.
4. **Choose OS** → *Raspberry Pi OS (other)* →
   **Raspberry Pi OS Lite (64-bit)**.

   > *Lite* means no graphical desktop — perfect for a server. It uses far
   > fewer resources and is more stable for always-on use.

5. **Choose Storage** → your SD card.
6. Click **Next** → **Edit Settings** and fill in:

   **General tab**
   - **Hostname**: `openhangar`
   - **Username / password**: choose a username (e.g. `pi`) and a strong
     password — **write it down**.
   - **Wi-Fi** *(optional)*: fill in only if you can't use a network cable.
   - **Locale**: your time zone and keyboard layout.

   **Services tab**
   - **Enable SSH** → *Use password authentication*.

   Save → Yes to apply.

7. **Yes** to write. Takes 2–5 minutes.
8. Eject the SD card safely, insert it into the Pi, connect the Ethernet
   cable and the power supply. The Pi boots automatically — no screen needed.

---

## Step 2 — Connect to your Pi

Wait about 60–90 seconds for the first boot to complete.

### Connect with SSH

SSH lets you type commands on the Pi from your own computer.

**Windows 10/11 — Terminal or Command Prompt:**

```
ssh pi@openhangar.local
```

**Mac / Linux — Terminal:**

```
ssh pi@openhangar.local
```

This works on most home networks. If you kept the default Raspberry Pi
hostname instead of setting it to `openhangar`, try `raspberrypi.local`
instead. If neither name works, see the fallback below.

```
ssh pi@raspberrypi.local
```

<details>
<summary><strong>Not working? Here's how to find the Pi on your network</strong></summary>

Log into your home router's admin page — usually at `http://192.168.1.1`
or `http://192.168.0.1` (check the label on the back of your router).
Look for a section called *Connected devices*, *DHCP clients*, or similar.
You should see a device named `openhangar` (or `raspberrypi` if you kept
the default) with a number like `192.168.1.105` next to it. Use that
number in your SSH command and anywhere this guide mentions
`openhangar.local`.

</details>

The first time you connect, type `yes` when asked about the host
fingerprint. Enter your password when prompted (nothing appears as you type
— that's normal).

When you see a prompt ending in `$`, you are on the Pi. All remaining
commands in this guide are typed in that SSH window.

---

## Step 3 — Update the system

```bash
sudo apt update && sudo apt upgrade -y
```

---

## Step 4 — Install Docker

Docker is the platform that runs OpenHangar.

```bash
curl -fsSL https://get.docker.com -o get-docker.sh
sudo sh get-docker.sh
```

Add your user to the `docker` group so you don't need `sudo` before every
Docker command:

```bash
sudo usermod -aG docker $USER
```

Log out and back in for the change to take effect:

```bash
exit
```

[Reconnect with SSH](#connect-with-ssh), then verify the installation:

```bash
docker run --rm hello-world
```

You should see *"Hello from Docker!"* in the output.

---

## Step 5 — Download and configure OpenHangar

### Create a working directory

```bash
mkdir ~/openhangar
cd ~/openhangar
```

### Create the data folders

OpenHangar runs inside its container as an unprivileged user with ID `1000`,
not as root. It needs to own the folders where it stores uploads and backups.
If you skip this step, Docker creates them owned by `root` on first start,
and the `web` container keeps restarting with a *Permission denied* error.

```bash
mkdir -p uploads backups logs
sudo chown 1000:1000 uploads backups logs
```

`logs` keeps OpenHangar's logs across updates: `logs/openhangar.log` for
its warnings and errors, `logs/openhangar-access.log` for the requests.

(The database folder, `db_data`, is handled automatically by the database
container. You don't need to create it.)

### Download the Compose file

```bash
curl -fsSL https://raw.githubusercontent.com/e2jk/OpenHangar/main/docker/docker-compose.raspberry-pi.yml \
     -o docker-compose.yml
```

### Fill in the secrets

Run this single command — it generates three random secrets, writes them
directly into the file, and then prints them so you can save them somewhere
safe:

```bash
DB_PASS=$(openssl rand -hex 20) && \
SECRET_KEY=$(openssl rand -hex 32) && \
BACKUP_KEY=$(openssl rand -hex 32) && \
sed -i \
  -e "s/CHANGE_THIS_db_password/$DB_PASS/g" \
  -e "s/CHANGE_THIS_secret_key_min_32_chars/$SECRET_KEY/" \
  -e "s/CHANGE_THIS_backup_enc_key/$BACKUP_KEY/" \
  docker-compose.yml && \
echo "" && \
echo "Secrets written to docker-compose.yml — save these somewhere safe:" && \
echo "" && \
echo "  DB password:     $DB_PASS" && \
echo "  Secret key:      $SECRET_KEY" && \
echo "  Backup enc. key: $BACKUP_KEY" && \
echo ""
```

Copy the three values that appear on screen into a password manager or
notes app. You'll need the **backup encryption key** if you ever need to
restore from a backup — keep it somewhere separate from the Pi itself.

> **Why these matter:** the *secret key* protects user sessions; the
> *backup encryption key* encrypts backup files. Neither can be recovered
> if lost.

---

## Step 6 — Start OpenHangar

```bash
docker compose pull        # download the images (takes a few minutes)
docker compose up -d       # start in the background
docker compose ps          # verify both db and web show "Up"
```

If `web` shows *Restarting*, wait 30 seconds and run `docker compose ps`
again — it waits for the database to be ready before starting.

---

## Step 7 — Open OpenHangar

From any device on the same network, open a browser and go to:

```
http://openhangar.local:8087
```

If you kept the default Raspberry Pi hostname, try:

```
http://raspberrypi.local:8087
```

or, if neither name works, replace `192.168.1.105` with
[the IP address you found earlier](#not-working-heres-how-to-find-the-pi-on-your-network):

```
http://192.168.1.105:8087
```

Click **Get Started** to create your admin account. The first account you
create becomes the administrator.

---

## Everyday commands

```bash
cd ~/openhangar

# Stop / start
docker compose stop
docker compose start

# Update to a new release
docker compose pull && docker compose up -d

# Take a manual backup
docker compose exec web flask backup-now
# → saved to ~/openhangar/backups/
```

> **Prefer automatic backups?** No cron job needed — set `OPENHANGAR_BACKUP_TIME`
> in your compose file's `environment:` block and the container backs itself up
> daily with automatic retention pruning. See
> [built-in daily scheduling](backup_restore.md#built-in-daily-scheduling-recommended).

```bash
# View live logs
docker compose logs -f web
```

---

## Plain HTTP: what it means, and when to switch to HTTPS

This guide sets OpenHangar up over plain `http://`. That keeps things
simple, with no certificates to manage, and it's fine for a home network
only you and your family use. Your browser will show a *Not secure* label
in the address bar, which is expected here.

There are two trade-offs to know about:

- **No app install, no offline mode.** Browsers only allow installing
  OpenHangar as an app on your phone's home screen, and reading your
  logbook offline, when the site is served over HTTPS. Over plain HTTP,
  OpenHangar works normally in the browser, but only while you're
  connected.
- **Passwords travel unencrypted on your network.** At home that's a small
  risk. If the Pi sits on a **network other people share**, such as club,
  hangar or airfield Wi-Fi, anyone on that network could read the
  passwords. In that case, set up HTTPS.

### Switching to HTTPS

There are two ways, depending on whether OpenHangar should be reachable
from outside your network:

- **Only on your network:** follow [Local HTTPS](#local-https) below. It
  needs no domain name and opens nothing to the internet. You install one
  certificate on each device, once.
- **From anywhere, for example to log flights from the airfield:** the
  [self-hosting guide](self-hosting.md) covers the full setup with Traefik
  as a reverse proxy, which gets a free certificate automatically from
  Let's Encrypt. It needs a **domain name** you control (for example
  `hangar.example.com`) pointed at your home's public IP address, and
  **port 443 forwarded** from your router to the Pi. That makes your
  instance reachable from the internet, so keep TOTP two-factor
  authentication on for every account.

Either way, once OpenHangar is served over HTTPS, remove the
`OPENHANGAR_SESSION_COOKIE_SECURE=false` line from your compose file (the
Local HTTPS add-on already turns it back to `true` for you).

---

## Local HTTPS

This serves OpenHangar at `https://openhangar.local` on your home or club
network, with a padlock in the address bar, app install and offline
logbook reading, and without exposing the Pi to the internet. No domain
name, port forwarding or internet access needed.

How it works: an add-on compose file starts two more containers next to
OpenHangar.

- **certs** creates a small *certificate authority* (CA) of your own on
  the Pi, once, valid for 10 years. It uses it to issue the certificate for
  your Pi's names and IP address, valid for 397 days, and renews that
  certificate by itself (see [Renewal](#renewal)).
- **Traefik**, the same reverse proxy as in the
  [self-hosting guide](self-hosting.md), serves OpenHangar over HTTPS with
  that certificate and redirects `http://` to `https://`.

Your devices don't know your CA yet, so you install its certificate on
each one, once. After that, every certificate it issues (renewals
included) is trusted automatically.

### Set it up

**1. Download the three add-on files** into the same folder as your
`docker-compose.yml`:

```bash
cd ~/openhangar
mkdir -p traefik certs
sudo chown 1000:1000 certs
RAW=https://raw.githubusercontent.com/e2jk/OpenHangar/main
curl -fsSL $RAW/docker/docker-compose.raspberry-pi.https.yml -o docker-compose.override.yml
curl -fsSL $RAW/docker/make-local-certs.py -o make-local-certs.py
curl -fsSL $RAW/docker/traefik/raspberry-pi-https.yml -o traefik/openhangar.yml
```

Docker Compose reads `docker-compose.override.yml` by itself, together
with `docker-compose.yml`, so all the [everyday commands](#everyday-commands)
stay exactly the same. Like `uploads` and `backups`, the `certs` folder
must belong to user `1000`, the user the containers run as.

**2. Tell it the names your devices use for the Pi.** The certificate is
only valid for the names and IP addresses listed in `LOCAL_HTTPS_NAMES`.
The default is `openhangar.local raspberrypi.local`. To add the Pi's IP
address (useful on devices that can't resolve `.local` names, such as some
Android phones), find it with `hostname -I` and write the list to a `.env`
file next to the compose files, which Docker Compose also reads by itself:

```bash
echo "LOCAL_HTTPS_NAMES=openhangar.local raspberrypi.local 192.168.1.105" > .env
```

Use your own Pi's name and IP. If you go by the IP address, give the Pi a
fixed one in your router (often called a *DHCP reservation*), so it
doesn't change.

**3. Remove the plain-HTTP cookie setting.** Delete the line
`- OPENHANGAR_SESSION_COOKIE_SECURE=false` from `docker-compose.yml`. The
add-on already sets it back to `true`, but the line no longer describes
your setup, and it would be wrong if the add-on were ever removed by
mistake. (To go back to plain HTTP later, see below.)

**4. Start it:**

```bash
docker compose up -d
docker compose ps          # db, web, certs and traefik should show "Up"
docker compose logs certs  # shows the CA's fingerprint, see below
```

OpenHangar is no longer reachable on port `8087`: Traefik, on ports 80
and 443, is now the only way in. That's what lets OpenHangar trust the
client address and `https://` scheme Traefik passes on (the add-on sets
`OPENHANGAR_PROXY_HOPS=1`, see
[Forwarded headers and allowed hosts](#forwarded-headers-and-allowed-hosts)).

**5. Install the CA certificate on every device** (next section), then
open `https://openhangar.local`.

### Install the certificate on each device

The file to install is `~/openhangar/certs/openhangar-ca.crt`. Copy it to
your computer, for example with:

```bash
scp pi@openhangar.local:openhangar/certs/openhangar-ca.crt .
```

(use your own username and Pi name; the file belongs to user `1000`, the
first account on the Pi, so with another account copy it out with `sudo cp`
first), then send it to your phones by email,
AirDrop, a messaging app or a USB cable. It's not secret: it only lets a
device recognise certificates your Pi issued. Its private key stays on the
Pi, in `certs/ca/`.

Before trusting it, you can check it's really yours: the SHA-256
fingerprint a device shows for it must match the one in
`docker compose logs certs`.

- **iPhone, iPad:** open the file (from Mail, Messages, AirDrop or the
  Files app); iOS says *Profile Downloaded*. Go to **Settings → General →
  VPN & Device Management**, tap the downloaded *OpenHangar local CA*
  profile and **Install**. Then turn on full trust, which iOS doesn't do by
  itself: **Settings → General → About → Certificate Trust Settings**,
  switch on *OpenHangar local CA*.
- **Android:** **Settings → Security & privacy → More security settings
  → Encryption & credentials → Install a certificate → CA certificate**,
  then pick the file (the menu names vary a little between phone makers;
  search Settings for *CA certificate*). Chrome uses it straight away.
  Firefox for Android only uses it once *Use third-party CA certificates*
  is on in its settings.
- **Windows:** double-click the file → **Install Certificate** → *Current
  User* → *Place all certificates in the following store* → **Trusted Root
  Certification Authorities**. Edge and Chrome use it after a restart.
- **macOS:** double-click the file to add it to the *login* keychain, then
  open it in **Keychain Access**, expand **Trust** and set *When using this
  certificate* to **Always Trust**. Safari and Chrome use it.
- **Linux:** in Chrome or Chromium, **Settings → Privacy and security →
  Security → Manage certificates**, and import it as a trusted authority
  (under *Local certificates → Custom*, or the *Authorities* tab in older
  versions).
- **Firefox (desktop)** keeps its own list on every system: **Settings →
  Privacy & Security → Certificates → View Certificates → Authorities →
  Import**, and tick *Trust this CA to identify websites*.

Open `https://openhangar.local`: the padlock shows, and the browser offers
to install OpenHangar as an app.

### Renewal

Nothing to do. The `certs` container checks once a day and issues a new
certificate, signed by the same CA, 30 days before the current one
expires. Traefik picks it up without a restart, and devices don't notice:
they trust the CA, not a particular certificate. A new certificate is
also issued at once when you change `LOCAL_HTTPS_NAMES`.

- **See when it expires:** `docker compose logs certs`, or
  `openssl x509 -in ~/openhangar/certs/server/openhangar.crt -noout -enddate`.
- **Change the names:** edit `LOCAL_HTTPS_NAMES` in `.env`, then run
  `docker compose up -d`.
- **Renew right now:**
  `docker compose exec certs python /opt/make-local-certs.py --force --touch /traefik`.

The CA itself lasts 10 years (its end date is in the `certs` log). After
that, delete `certs/openhangar-ca.crt` and `certs/ca/`, run
`docker compose restart certs`, and install the new CA certificate on
every device.

**Keep `certs/ca/` safe and private.** Copy the `certs` folder somewhere
safe along with your backups: if it's lost, the Pi makes a new CA and every
device has to trust the new one. But whoever has the key in `certs/ca/` can
make certificates your devices trust for *any* website, so never share it
or leave copies lying around.

### Going back to plain HTTP

```bash
cd ~/openhangar
docker compose down
mv docker-compose.override.yml docker-compose.override.yml.off
```

Put `- OPENHANGAR_SESSION_COOKIE_SECURE=false` back in
`docker-compose.yml`, then `docker compose up -d --remove-orphans`.
OpenHangar is at `http://openhangar.local:8087` again.

### Why not a self-signed certificate

A self-signed certificate (one made for the site itself, signed by no
CA) seems simpler, but every device shows a full-page security warning
each time, and Chrome still refuses to register OpenHangar's service
worker on a certificate it doesn't trust. So it gives the warnings without
the benefits: no app install, no offline logbook. Trusting a CA once, as
above, avoids both.

### Other options

- **Tailscale** (`tailscale serve`): if you use [Tailscale](https://tailscale.com/),
  `tailscale serve` puts OpenHangar on a `*.ts.net` name with a publicly
  trusted certificate. No ports to open and nothing to install per device
  beyond the Tailscale app, and it also gives you access from the
  airfield. The downside: it depends on a third-party account, and every
  device needs Tailscale.
- **Let's Encrypt with a DNS challenge**, for those who own a domain name:
  point a name such as `hangar.example.com` at the Pi's private address
  (`192.168.x.x`) and let Traefik prove ownership through your DNS
  provider (Traefik's `dnsChallenge`) instead of over the internet. Nothing
  is exposed and no device needs a certificate installed, but it needs an
  API token from your DNS provider: see the
  [Traefik documentation](https://doc.traefik.io/traefik/https/acme/#dnschallenge)
  and the [self-hosting guide](self-hosting.md).

---

## Troubleshooting

**"Connection refused" in the browser**
- Run `docker compose ps` — both containers should say *Up*.
- Run `docker compose logs` to look for errors.
- Confirm you're on the same network as the Pi.

**`web` container keeps restarting**
- Check `docker compose logs web` for details.
- If you see a database connection error, the secrets command above may not
  have run completely — try running it again, then `docker compose up -d`.
- If you see *Permission denied* on `/data/uploads` or `/data/backups`, the
  data folders are owned by the wrong user. Fix them with
  `sudo chown -R 1000:1000 ~/openhangar/uploads ~/openhangar/backups`, then
  `docker compose up -d`.

**The setup wizard or login page just reloads (or shows "400 Bad Request")**
- Your `docker-compose.yml` is probably missing the line
  `- OPENHANGAR_SESSION_COOKIE_SECURE=false` in the `web` service's
  `environment:` block. Older copies of the Raspberry Pi compose file didn't
  have it. Without it, the browser won't send the login cookie back over
  plain `http://`. Add the line, run `docker compose up -d`, and reload the
  page. See
  [`OPENHANGAR_SESSION_COOKIE_SECURE`](configuration.md#openhangar_session_cookie_secure).

**Local HTTPS: `certs` or `traefik` keeps restarting, or the browser warns**
- `docker compose logs certs` with *Permission denied*: the `certs` folder
  belongs to the wrong user. Fix it with
  `sudo chown -R 1000:1000 ~/openhangar/certs`, then `docker compose up -d`.
- *bind source path does not exist*: one of the add-on files or folders
  is missing or misnamed; repeat [step 1](#set-it-up).
- A certificate warning on one device only: that device doesn't trust the
  CA yet (on iOS, check *Certificate Trust Settings*), or you're using a
  name or IP address missing from `LOCAL_HTTPS_NAMES`.

**Start completely fresh** *(deletes all data)*

```bash
docker compose down
sudo rm -rf ~/openhangar/db_data ~/openhangar/uploads   # owned by the containers' users, so sudo is needed
docker compose up -d
```

> Your backup archives in `~/openhangar/backups/` are left untouched.

---

## Next steps

Now that OpenHangar is running, the [self-hosting guide](self-hosting.md)
explains all the optional features:
- **Aviation map overlay** (OpenAIP API key)
- **Email notifications** (SMTP)
- **Automated backups and restore**
- **HTTPS** for access from outside your network (for HTTPS on your own
  network only, see [Local HTTPS](#local-https))
- **Multiple organisations** sharing one installation

---

## Security note

This setup is accessible to devices on your local network only, which is
fine for home or small-club use. Do **not** forward port 8087 on your
router to the Pi without first adding HTTPS and additional hardening.
See the [self-hosting guide](self-hosting.md) for details.

### Forwarded headers and allowed hosts

The direct LAN compose sets `OPENHANGAR_PROXY_HOPS=0`: client-supplied forwarding
headers cannot impersonate another address or change generated links. Leave that
setting in place while connecting directly to port 8087. If adding a reverse proxy,
first make the application port reachable only through that trusted proxy, then
configure its actual hop count as described in the
[configuration reference](configuration.md#openhangar_proxy_hops).
The [Local HTTPS](#local-https) add-on does both for you: it closes port 8087 and
sets `OPENHANGAR_PROXY_HOPS=1` for Traefik, which replaces any forwarding headers
a client sends with its own.

To restrict accepted hostnames, uncomment `OPENHANGAR_TRUSTED_HOSTS` in the compose
file and include your Pi's actual LAN IP, every hostname your devices use, and
`localhost,127.0.0.1` for healthchecks. For example:
`openhangar.local,raspberrypi.local,192.168.1.50,localhost,127.0.0.1`.
An omitted alias/IP returns HTTP 400; use your own IP in place of the example.
