# Securing CTV with HTTPS

CTV speaks plain HTTP on port 8000 (see [ARCHITECTURE.md](ARCHITECTURE.md#2-ports-and-protocols)). This guide adds
HTTPS for **phones and browsers**. You can use either of two kinds of certificate:

- **[Option A: your own local CA](#4-option-a-your-own-local-certificate-authority)**. It works with no domain and no
  internet, but you install the CA certificate once on every phone and PC.
- **[Option B: a certificate from a public CA](#5-option-b-a-certificate-signed-by-a-public-authority)** (Let's Encrypt
  or a commercial CA). Every device trusts it automatically, but you need a domain name you own.

Both use the same setup: a reverse proxy, a firewall rule, and new URLs on your phones.

- [1. What changes and what doesn't](#1-what-changes-and-what-doesnt)
- [2. Pick a host name](#2-pick-a-host-name)
- [3. Choosing between A and B](#3-choosing-between-a-and-b)
- [4. Option A: your own local certificate authority](#4-option-a-your-own-local-certificate-authority)
- [5. Option B: a certificate signed by a public authority](#5-option-b-a-certificate-signed-by-a-public-authority)
- [6. The reverse proxy](#6-the-reverse-proxy)
- [7. Limit plain HTTP to the TVs](#7-limit-plain-http-to-the-tvs)
- [8. Switch phones and bookmarks to HTTPS](#8-switch-phones-and-bookmarks-to-https)
- [9. Verify](#9-verify)
- [10. Troubleshooting](#10-troubleshooting)

---

## 1. What changes and what doesn't

```mermaid
flowchart LR
    PHONE["📱 Phone / 💻 PC"] -- "HTTPS :443<br/>(TLS ends here)" --> PROXY["Reverse proxy<br/>Caddy or nginx"]
    PROXY -- "HTTP 127.0.0.1:8000" --> CTV["CTV :8000"]
    TV["📺 TV"] -- "HTTP :8000 /stream · /media<br/>(allowed only from TV IPs)" --> CTV
    CTV -- "DLNA · SSDP · WoL<br/>webOS wss :3001 (unchanged)" --> TV
```

- **A reverse proxy handles TLS** and passes requests to CTV on `127.0.0.1:8000`. CTV itself is unchanged. The web UI
  builds its links from `location.origin`, so the bookmarklet and the shortcut URLs shown in the UI switch to `https://`
  by themselves.
- **The TV keeps fetching video over plain HTTP on port 8000.** DLNA renderers, LG included, can't be relied on to play
  `https://` URLs, and you can't add your own CA to a TV. CTV sends the TV `http://<server-ip>:8000/stream/…`, as it
  does today. A firewall rule ([section 7](#7-limit-plain-http-to-the-tvs)) lets only the TVs reach port 8000.
- **The connection to the LG TV** (webOS, `wss://:3001`) already uses TLS and doesn't change.
- **HTTPS encrypts traffic and proves the server's identity. CTV's own sign-in decides who can use it.** Without HTTPS,
  passwords, session cookies and API tokens cross the LAN in clear text, so anyone who can watch the network can take
  over an account. Behind HTTPS the session cookie is marked `Secure` automatically (uvicorn trusts the proxy's
  `X-Forwarded-Proto` from `127.0.0.1`). After switching, sign in again on each device so it gets a `Secure` cookie.
- What you gain: nobody on the network can read or change what you send. The *Send to TV* bookmarklet works on
  `https://` pages (browsers block a request from an HTTPS page to an HTTP address). Browsers also offer
  HTTPS-only features, such as installing CTV as an app (PWA) with a share target.

## 2. Pick a host name

A certificate is issued for names and, optionally, IP addresses. Decide what you'll type in the browser:

| Name | Works with | How devices find it |
|---|---|---|
| `ctv.home.arpa` (the reserved name for home networks, RFC 8375) | Option A only | DNS entry on your router, or `/etc/hosts` on PCs |
| `192.168.50.226` (the server's IP) | Option A only | Nothing to set up. Needs a fixed DHCP lease. |
| `ctv.example.com` (a domain you own) | A or B | DNS record pointing to the server's LAN IP ([5.1](#51-dns-for-a-public-name-that-points-to-a-lan-address)) |

Public CAs never issue certificates for private IPs, `.local`, `.lan` or `.home.arpa`. Phones can't edit their hosts
file, so with a `home.arpa` name you add a DNS entry on the router. On dnsmasq, Pi-hole or OpenWrt that's
`address=/ctv.home.arpa/192.168.50.226`. Most home routers call this "local DNS" or "static DNS host". Putting both the
name and the IP in the certificate lets you fall back to the IP if DNS isn't set up.

This guide uses `ctv.home.arpa`, `192.168.50.226` and `ctv.example.com` as examples. Replace them with your own.

## 3. Choosing between A and B

| | A: local CA | B: public CA |
|---|---|---|
| Needs a domain | No | Yes (about €10 a year) |
| Needs internet | No | For issuance and renewal only, via DNS validation. Nothing is exposed to the internet. |
| Trusted by | Only devices where you install the CA | Every device and app, with no setup |
| Android apps (HTTP Shortcuts, …) | Many apps ignore user-installed CAs ([4.5](#45-install-the-ca-on-each-device)) | Work |
| Renewal | Once a year, one command | Automatic, every 1–3 months |
| Leaks the name | No | Yes, the host name appears in public Certificate Transparency logs |

**Recommendation:** use **B** if you own a domain or don't mind buying one; it's less work per device and nothing breaks
on Android. Use **A** for a fully offline setup, or if you don't want a domain.

## 4. Option A: your own local certificate authority

You create a private CA (a key and a self-signed certificate), use it to sign a server certificate for CTV, and install
the CA certificate as trusted on each device. This takes OpenSSL 3.x (`openssl version`), which Ubuntu and Debian
already include. These commands were tested with OpenSSL 3.5.

> **Shortcut:** Caddy can run a local CA by itself (`tls internal`) and renews automatically. You still install its root
> certificate (`/var/lib/caddy/.local/share/caddy/pki/authorities/local/root.crt`) on every device. The manual steps
> below give you control over the name constraints and the validity periods.

### 4.1 Create the CA (once)

Work in a private directory. The CA key is the most sensitive file in this setup: anyone who has it can make
certificates that your devices trust.

```sh
sudo install -d -m 700 /etc/ctv-tls && cd /etc/ctv-tls

sudo openssl req -x509 -new -newkey ec -pkeyopt ec_paramgen_curve:P-256 -noenc \
  -keyout ca.key -out ca.crt -days 3650 \
  -subj "/CN=CTV Home CA" \
  -addext "basicConstraints=critical,CA:TRUE,pathlen:0" \
  -addext "keyUsage=critical,keyCertSign,cRLSign" \
  -addext "nameConstraints=critical,permitted;DNS:home.arpa,permitted;DNS:ctv,permitted;IP:192.168.50.0/255.255.255.0"
sudo chmod 600 ca.key
```

- `ca.crt` is the public part you install on devices (valid for 10 years). `ca.key` stays on the server, or better on a
  USB stick that you plug in only to sign.
- **Name constraints** limit what this CA can vouch for: names under `home.arpa`, the bare name `ctv`, and addresses
  in `192.168.50.0/24`. If the key ever leaks, nobody can use it to impersonate your bank to your phone. Edit the list
  to match your names and subnet **before** you install the CA anywhere, because changing it later means a new CA. Add
  `permitted;DNS:example.com` if you use a domain name with Option A.
- `pathlen:0` means the CA can sign server certificates but not other CAs.
- To protect the key with a password, replace `-noenc` with nothing. OpenSSL then asks for a passphrase every time it
  signs.

### 4.2 Create the server key and certificate request

```sh
sudo openssl req -new -newkey ec -pkeyopt ec_paramgen_curve:P-256 -noenc \
  -keyout ctv.key -out ctv.csr -subj "/CN=ctv.home.arpa"
sudo chmod 600 ctv.key
```

### 4.3 Sign the server certificate

List **every** name and IP you'll type in the browser under `subjectAltName`. Browsers ignore the CN.

```sh
sudo tee ctv.ext >/dev/null <<'EOF'
basicConstraints=critical,CA:FALSE
keyUsage=critical,digitalSignature
extendedKeyUsage=serverAuth
subjectAltName=DNS:ctv.home.arpa,DNS:ctv,IP:192.168.50.226
EOF

sudo openssl x509 -req -in ctv.csr -CA ca.crt -CAkey ca.key -CAcreateserial \
  -days 397 -sha256 -extfile ctv.ext -out ctv.crt

# Server certificate followed by the CA: this is what the proxy sends to clients
sudo sh -c 'cat ctv.crt ca.crt > ctv-fullchain.crt'
```

The validity is 397 days because Apple devices reject certificates from a user-installed CA that are valid for more than
825 days, and some clients warn above 398.

### 4.4 Check the result

```sh
openssl verify -CAfile ca.crt ctv.crt                       # ctv.crt: OK
openssl x509 -in ctv.crt -noout -ext subjectAltName -dates  # names, IP, expiry date
```

### 4.5 Install the CA on each device

Copy only **`ca.crt`** to each device, by download, USB or e-mail. Never copy `ca.key`.

| Device | Steps |
|---|---|
| **Android** | *Settings → Security & privacy → More security settings → Encryption & credentials → Install a certificate → CA certificate*, then pick `ca.crt`. The menu path differs by vendor; search Settings for "CA certificate". Chrome trusts it at once. **Apps:** since Android 7, apps ignore user-installed CAs unless they opt in. If a shortcut app such as HTTP Shortcuts fails with a certificate error, look in its settings for an option to accept self-signed or user certificates, or use Option B. |
| **iPhone / iPad** | Open `ca.crt` in Safari (or AirDrop it) → *Settings → Profile Downloaded → Install*. Then **also** go to *Settings → General → About → Certificate Trust Settings* and switch on full trust for "CTV Home CA". Without that second step Safari still refuses the certificate. Shortcuts then trusts it too. |
| **Windows** | `certutil -addstore -f Root ca.crt` in an administrator prompt, or double-click → *Install Certificate → Local Machine → Trusted Root Certification Authorities*. Chrome and Edge use this store. |
| **macOS** | `sudo security add-trusted-cert -d -r trustRoot -k /Library/Keychains/System.keychain ca.crt`, or open it in Keychain Access → *System* → double-click → *Trust → Always Trust*. |
| **Linux** | Debian/Ubuntu: `sudo cp ca.crt /usr/local/share/ca-certificates/ctv-home-ca.crt && sudo update-ca-certificates`. Fedora: copy it to `/etc/pki/ca-trust/source/anchors/` and run `sudo update-ca-trust`. Chrome on Linux uses its own store: *Settings → Privacy and security → Security → Manage certificates → Authorities → Import*. |
| **Firefox (any OS)** | Firefox has its own store: *Settings → Privacy & Security → Certificates → View Certificates → Authorities → Import*, then tick "Trust this CA to identify websites". |

### 4.6 Renew the server certificate (once a year)

Re-sign the existing request. The key and the CA stay the same, so devices need no change:

```sh
cd /etc/ctv-tls
sudo openssl x509 -req -in ctv.csr -CA ca.crt -CAkey ca.key -CAcreateserial \
  -days 397 -sha256 -extfile ctv.ext -out ctv.crt
sudo sh -c 'cat ctv.crt ca.crt > ctv-fullchain.crt'
sudo systemctl reload caddy      # or: sudo systemctl reload nginx
```

Put a reminder in your calendar a month before the `notAfter` date. To add a name later, edit `ctv.ext` and run the
same commands. The new name must be within the CA's name constraints.

### 4.7 If the CA key leaks or is lost

A private CA has no working revocation. Remove "CTV Home CA" from every device, create a new CA ([4.1](#41-create-the-ca-once)),
and install the new `ca.crt` everywhere. Name constraints limit the damage in the meantime.

## 5. Option B: a certificate signed by a public authority

A public CA checks that you control the domain and then signs your certificate. **Let's Encrypt** is free and fully
automated through the ACME protocol, which is what this section uses. Commercial CAs work the same way, with a manual
request ([5.4](#54-any-other-ca-manual-csr)).

CTV isn't reachable from the internet, so use the **DNS-01 challenge**: the ACME client proves control by creating a
temporary TXT record (`_acme-challenge.ctv.example.com`) through your DNS provider's API. No port is opened on the router.

### 5.1 DNS for a public name that points to a LAN address

Create an `A` record `ctv.example.com → 192.168.50.226` at your DNS provider. It's a private address, so it works only
inside your LAN, which is what you want. (Alternatively, use split DNS: define the record only on the router's DNS.
The DNS-01 challenge still works, because it only needs the public TXT record.)

**DNS rebinding protection:** some routers and Pi-hole block public names that resolve to private addresses. If
`nslookup ctv.example.com` from a phone returns nothing, allow the domain. dnsmasq: `rebind-domain-ok=/example.com/`;
FRITZ!Box: *Home Network → Network → Network Settings → DNS Rebind Protection → add the host name*.

**Privacy:** every public certificate is logged in Certificate Transparency logs, so `ctv.example.com` becomes public.
To hide the host name, request a wildcard `*.example.com` instead. Wildcards require DNS-01 anyway.

### 5.2 Get an API token from the DNS provider

Create a token limited to editing DNS records of `example.com`. Cloudflare: *My Profile → API Tokens → Create Token →
"Edit zone DNS" → Zone: example.com*. Other providers have similar tokens. certbot, acme.sh and Caddy each support
dozens of providers. If yours has no API, use acme.sh's `--dns` manual mode or delegate `_acme-challenge` to a provider
that does, such as [acme-dns](https://github.com/joohoi/acme-dns).

### 5.3 Issue and auto-renew with certbot (Cloudflare example)

```sh
sudo apt install certbot python3-certbot-dns-cloudflare

sudo install -d -m 700 /etc/letsencrypt/secrets
echo 'dns_cloudflare_api_token = <your-token>' | sudo tee /etc/letsencrypt/secrets/cloudflare.ini >/dev/null
sudo chmod 600 /etc/letsencrypt/secrets/cloudflare.ini

# Use --test-cert first to try it out against the staging CA (no rate limits), then run without it.
sudo certbot certonly --dns-cloudflare \
  --dns-cloudflare-credentials /etc/letsencrypt/secrets/cloudflare.ini \
  -d ctv.example.com \
  --deploy-hook 'systemctl reload caddy || systemctl reload nginx'
```

The result is at `/etc/letsencrypt/live/ctv.example.com/`:
- `fullchain.pem`: certificate plus intermediate. The proxy uses this one.
- `privkey.pem`: private key.

The certbot package installs a systemd timer (`systemctl list-timers | grep certbot`) that renews the certificate before
it expires and runs the deploy hook. Test it with `sudo certbot renew --dry-run`.

Public certificates are getting shorter-lived: the CA/Browser Forum maximum is 200 days since March 2026 and drops to 47
days by 2029. Let's Encrypt certificates last 90 days or less. **Automatic renewal is required**, so don't copy
certificates around by hand.

**Caddy instead of certbot:** Caddy can do all of this by itself, but DNS providers are plugins, so you need a custom
build: `xcaddy build --with github.com/caddy-dns/cloudflare`, or a prebuilt binary from caddyserver.com/download with the
plugin ticked. Then use `tls { dns cloudflare {env.CF_API_TOKEN} }` in the Caddyfile instead of the `tls <cert> <key>` line.

### 5.4 Any other CA (manual CSR)

Paid CAs (and ACME CAs used by hand) follow the classic flow:

1. **Create a key and a certificate signing request (CSR)** on the server. The key never leaves it.
   ```sh
   cd /etc/ctv-tls
   sudo openssl req -new -newkey ec -pkeyopt ec_paramgen_curve:P-256 -noenc \
     -keyout ctv.key -out ctv.csr \
     -subj "/CN=ctv.example.com" -addext "subjectAltName=DNS:ctv.example.com"
   sudo chmod 600 ctv.key
   openssl req -in ctv.csr -noout -text      # check the name before you submit it
   ```
   If the CA doesn't accept ECDSA keys, use `-newkey rsa:3072` instead.
2. **Submit** the contents of `ctv.csr` in the CA's order form. Choose a *DV* (domain-validated) certificate; OV and EV
   add nothing for a home server.
3. **Prove domain control** the way the CA asks: a DNS TXT record (the only option that works for a LAN-only server),
   an e-mail to `admin@example.com`, or a file served over HTTP from the internet.
4. **Download** the issued certificate and the CA's intermediate certificate (the "chain" or "CA bundle"). Join them,
   server certificate first:
   ```sh
   sudo sh -c 'cat ctv.example.com.crt intermediate.crt > ctv-fullchain.crt'
   openssl verify -untrusted intermediate.crt ctv.example.com.crt     # should say OK (uses the system's roots)
   ```
5. **Use** `ctv-fullchain.crt` and `ctv.key` in the proxy, as in [section 6](#6-the-reverse-proxy).
6. **Renew** before expiry by repeating steps 1–5. With lifetimes shrinking to months, prefer a CA that supports ACME,
   so certbot or acme.sh can automate it. Most commercial CAs do (with EAB credentials: `certbot --eab-kid … --eab-hmac-key … --server <CA ACME URL>`).

## 6. The reverse proxy

Install the proxy **on the host**. This works the same whether CTV runs under systemd or in Docker with host networking.
Use **Caddy** (simplest, recommended) or nginx.

Point the certificate paths at your option:

| | Certificate | Key |
|---|---|---|
| Option A | `/etc/ctv-tls/ctv-fullchain.crt` | `/etc/ctv-tls/ctv.key` |
| Option B, certbot | `/etc/letsencrypt/live/ctv.example.com/fullchain.pem` | `/etc/letsencrypt/live/ctv.example.com/privkey.pem` |
| Option B, manual | `/etc/ctv-tls/ctv-fullchain.crt` | `/etc/ctv-tls/ctv.key` |

The proxy needs to read the key. For Caddy: `sudo chgrp caddy /etc/ctv-tls /etc/ctv-tls/ctv.key && sudo chmod 750 /etc/ctv-tls && sudo chmod 640 /etc/ctv-tls/ctv.key`
(for certbot files, apply the same to `/etc/letsencrypt/live` and `/etc/letsencrypt/archive`). nginx reads keys as
root, so it needs no change.

### Caddy

```sh
sudo apt install caddy
```

`/etc/caddy/Caddyfile`:

```caddy
{
	auto_https disable_certs     # we bring our own certificate; keeps the http → https redirect
}

ctv.home.arpa, ctv, 192.168.50.226 {
	tls /etc/ctv-tls/ctv-fullchain.crt /etc/ctv-tls/ctv.key
	encode zstd gzip
	reverse_proxy 127.0.0.1:8000
	# Optional access control (hash with: caddy hash-password):
	# basic_auth { me $2a$14$... }
}
```

```sh
sudo systemctl reload caddy
```

Caddy streams Server-Sent Events (`/api/events`) without buffering and passes Range requests (seeking in *Play in
browser*) through unchanged. It also redirects port 80 to HTTPS.

### nginx

```sh
sudo apt install nginx && sudo rm /etc/nginx/sites-enabled/default
```

`/etc/nginx/sites-available/ctv`, then `sudo ln -s ../sites-available/ctv /etc/nginx/sites-enabled/`:

```nginx
server {
    listen 80;
    server_name ctv.home.arpa ctv 192.168.50.226;
    return 301 https://$host$request_uri;
}

server {
    listen 443 ssl;
    http2 on;
    server_name ctv.home.arpa ctv 192.168.50.226;

    ssl_certificate     /etc/ctv-tls/ctv-fullchain.crt;
    ssl_certificate_key /etc/ctv-tls/ctv.key;
    ssl_protocols       TLSv1.2 TLSv1.3;

    client_max_body_size 20m;             # configuration import

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto https;
        proxy_set_header Connection "";
    }

    location = /api/events {               # live updates (SSE): no buffering, long-lived
        proxy_pass http://127.0.0.1:8000;
        proxy_http_version 1.1;
        proxy_set_header Connection "";
        proxy_buffering off;
        proxy_cache off;
        proxy_read_timeout 24h;
    }
}
```

```sh
sudo nginx -t && sudo systemctl reload nginx
```

**HSTS** (`Strict-Transport-Security`) tells browsers never to use HTTP for the name again. Add it only once HTTPS works
on every device. With Option A, a device that doesn't have the CA would then get no way to bypass the warning.

## 7. Limit plain HTTP to the TVs

After the proxy is in place, port 8000 needs to be reachable only by the proxy (localhost) and the TVs. Don't bind CTV
to `127.0.0.1` with `CTV_HOST`: the TV must still reach port 8000. Instead, add a firewall rule for that one port and
leave everything else as it is. A blanket "deny incoming" firewall such as plain `ufw enable` can break SSDP discovery,
because the TVs' replies to multicast M-SEARCH aren't recognized as part of an existing connection.

nftables (present on Ubuntu/Debian). Replace the addresses with your TVs' IPs:

```sh
sudo install -d /etc/nftables.d
sudo tee /etc/nftables.d/ctv.nft >/dev/null <<'EOF'
# Re-loadable: the first two lines remove the previous version of this table.
table inet ctv
delete table inet ctv

table inet ctv {
    set tvs {
        type ipv4_addr
        elements = { 192.168.50.50 }          # every TV, comma separated
    }
    chain input {
        type filter hook input priority 0; policy accept;
        tcp dport 8000 iif "lo" accept
        tcp dport 8000 ip saddr @tvs accept
        tcp dport 8000 drop
    }
}
EOF
sudo nft -f /etc/nftables.d/ctv.nft

# Load it at boot with a unit of its own
sudo tee /etc/systemd/system/ctv-firewall.service >/dev/null <<'EOF'
[Unit]
Description=CTV: allow port 8000 only from localhost and the TVs
Wants=network-pre.target
Before=network-pre.target

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/sbin/nft -f /etc/nftables.d/ctv.nft
ExecStop=/usr/sbin/nft delete table inet ctv

[Install]
WantedBy=multi-user.target
EOF
sudo systemctl daemon-reload && sudo systemctl enable --now ctv-firewall.service
```

The rule has a unit of its own rather than going into the stock `nftables.service`, because that file starts with
`flush ruleset`, which would also wipe Docker's firewall rules whenever it is reloaded.

- Give each TV a **fixed DHCP lease** on the router, or the rule will block it after its address changes.
- This applies to Docker too: with `network_mode: host`, CTV's port is a normal host socket, so the input chain sees it.
- To add a TV later, add its IP to `elements` in the file and run `sudo systemctl restart ctv-firewall`.
- The update self-test starts a temporary CTV on a spare port on localhost, so the rule doesn't affect it.

## 8. Switch phones and bookmarks to HTTPS

| What | Change to |
|---|---|
| Browser bookmarks, home-screen icon | `https://ctv.home.arpa/` (no `:8000`) |
| Android *HTTP Shortcuts* share action | `https://ctv.home.arpa/api/submit/form` |
| iPhone Shortcuts *Get contents of URL* | `https://ctv.home.arpa/api/submit/form` |
| TV on/off shortcuts | `https://ctv.home.arpa/api/tv/on`, `…/api/tv/off` |
| Bookmarklet | Open the *Send from phone* tab over HTTPS and drag the bookmarklet again. It's generated from the page's address. |
| `curl` | `curl -d url='https://youtu.be/…' https://ctv.home.arpa/api/submit/form` (add `--cacert ca.crt` on a machine without the CA installed) |

Nothing changes on the TVs page: the TVs are still told to fetch from `http://<server-ip>:8000`.

## 9. Verify

```sh
# Certificate chain and names, as a client sees them (Option A: add -CAfile /etc/ctv-tls/ca.crt)
openssl s_client -connect ctv.home.arpa:443 -servername ctv.home.arpa </dev/null 2>/dev/null \
  | grep -E 'subject=|issuer=|Verify return code'                  # Verify return code: 0 (ok)

curl -sS https://ctv.home.arpa/api/stats                         # API through the proxy
curl -sSN https://ctv.home.arpa/api/events | head -3             # SSE arrives at once, not in bursts
curl -sS -o /dev/null -w '%{http_code}\n' http://ctv.home.arpa/  # 301 or 308 → HTTPS
```

Then:
1. Open `https://ctv.home.arpa` on a phone: it should show a padlock with no warning.
2. Play a video on the TV. It still streams, which proves the TVs are allowed through the port 8000 rule.
3. From a PC that isn't a TV, `curl -m 3 http://192.168.50.226:8000/` should time out.
4. Check the expiry date: `echo | openssl s_client -connect ctv.home.arpa:443 2>/dev/null | openssl x509 -noout -enddate`.

## 10. Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `NET::ERR_CERT_AUTHORITY_INVALID` / "not trusted" | Option A: the CA isn't installed on that device, or (on iOS) full trust isn't switched on. Firefox needs its own import. |
| `ERR_CERT_COMMON_NAME_INVALID` | The address you typed isn't in `subjectAltName`. Add it to `ctv.ext` and re-sign ([4.6](#46-renew-the-server-certificate-once-a-year)). |
| Safari: "certificate is not standards compliant" | The certificate is valid for more than 825 days, or the server certificate lacks `extendedKeyUsage=serverAuth`. |
| Option A: rejected even though the CA is installed | The name or IP is outside the CA's name constraints ([4.1](#41-create-the-ca-once)). Make a new CA with the right constraints. |
| The name doesn't resolve on the phone | Router DNS entry missing, or rebind protection is blocking a public name with a private IP ([5.1](#51-dns-for-a-public-name-that-points-to-a-lan-address)). Private DNS (DoH/DoT) on the phone also bypasses the router. |
| Android shortcut app: SSL error, but Chrome works | The app doesn't trust user CAs ([4.5](#45-install-the-ca-on-each-device)). Use the app's option to accept the certificate, or Option B. |
| UI loads, but live updates lag or arrive in bursts | The proxy buffers SSE. With nginx, check the `/api/events` block (`proxy_buffering off`). |
| `502 Bad Gateway` | CTV isn't running on 127.0.0.1:8000: `systemctl status ctv` or `docker compose ps`. |
| The TV stopped playing after the firewall change | The TV's IP isn't in the `tvs` set (did its DHCP address change?). `sudo nft list set inet ctv tvs`. |
| certbot: "DNS problem: NXDOMAIN looking up TXT" | The token can't edit the zone, or the provider is slow. Add `--dns-cloudflare-propagation-seconds 60`. |
| Let's Encrypt rate limit | Test with `--test-cert` (staging) before issuing real certificates. |
