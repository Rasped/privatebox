# Browser warning and certificates

**Your browser will warn you the first time you open a PrivateBox page. That is expected.**
Public authorities do not issue certificates for private `.lan` names, so each PrivateBox signs its own.

- **Simplest:** connected directly to your PrivateBox, choose **Advanced** and continue past the warning.
  Do this only for the six [management names](../../../README.md#after-installation), never for other websites.
- **Stricter:** follow the steps below to verify the certificate and remove the warning. Do this if other people
  or devices you do not trust share the Trusted network.

Caddy issues certificates for the six [management names](../../../README.md#after-installation) using a
[local certificate authority](https://caddyserver.com/docs/automatic-https#local-https).
Each installation has its own root, so repeat these steps after a reinstall.

## 1. Export the public root

Use the physical Proxmox console or an SSH connection whose host key you already verified.
Do this while you still have access to the original Proxmox management address.
Run as root on Proxmox with management VM 9000 running.

```bash
qm guest exec 9000 -- openssl x509 -in /opt/caddy/data/pki/authorities/local/root.crt |
  jq -er 'select(.exitcode == 0) | ."out-data" | strings' > /root/privatebox-root.crt
openssl x509 -in /root/privatebox-root.crt -noout -dates -fingerprint -sha256
```

Record the SHA-256 fingerprint from this trusted session. Stop if either command fails or the dates are invalid.
If the guest agent is unavailable, check VM 9000 and its `qemu-guest-agent` service.
Copy only `privatebox-root.crt`. Keep the CA private key and the rest of the Caddy data directory on the VM.

## 2. Compare the fingerprint on the test computer

From a new folder on your computer, use the same verified SSH host you used for setup.
Replace `PVE_HOST` with that address. If your test computer has no access to the host, transfer the public file via removable media.

```sh
scp root@PVE_HOST:/root/privatebox-root.crt .
openssl x509 -in privatebox-root.crt -noout -dates -fingerprint -sha256
```

On Windows without OpenSSL, run the following in PowerShell after copying the file.
The fingerprint covers the decoded certificate, so hashing the text file directly gives a different result.

```powershell
certutil -decode privatebox-root.crt privatebox-root.cer
certutil -hashfile privatebox-root.cer SHA256
```

Compare every digit with the Proxmox fingerprint, ignoring case, spaces and colons.
If anything differs, stop. Check that you reached the right machine and repeat the export.

## 3. Test before changing trust settings

Connect to [Trusted](getting-started.md#4-test-one-client). From the folder containing the verified file,
run this [curl check](https://curl.se/docs/sslcerts.html) (use `curl.exe` on Windows).

```sh
curl --cacert privatebox-root.crt --fail --show-error --silent --output /dev/null --write-out '%{http_code}\n' https://privatebox.lan/
```

On Windows replace `/dev/null` with `NUL`. Expect HTTP 200. This check leaves your trust settings unchanged.
Repeat with `https://proxmox.lan/` to check the hypervisor.
If the check fails, [check DNS and TLS](troubleshooting-guide.md#dashboard-or-certificate-errors) before continuing.

## 4. Optional browser trust

Trust this CA only on devices you administer. A trusted root can authenticate sites outside `.lan`.
Anyone with its signing key could impersonate those sites. For a short trial you can stop after the curl check.

- [macOS](https://support.apple.com/guide/keychain-access/change-the-trust-settings-of-a-certificate-kyca11871/mac)
  — In Keychain Access, import the verified certificate into your login keychain. Double-click it,
  expand **Trust**, set **Secure Sockets Layer (SSL)** to **Always Trust** and save.
- [Windows](https://learn.microsoft.com/en-us/powershell/module/pki/import-certificate)
  — In PowerShell, run `Import-Certificate -FilePath .\privatebox-root.cer -CertStoreLocation Cert:\CurrentUser\Root`
  using the decoded file from step 2.
- [Ubuntu](https://documentation.ubuntu.com/server/how-to/security/install-a-root-ca-certificate-in-the-trust-store/)
  or Debian — The following installs the root system-wide.

```sh
sudo install -m 0644 privatebox-root.crt /usr/local/share/ca-certificates/privatebox-root.crt
sudo update-ca-certificates
```

Restart the browser and open `https://privatebox.lan`. If a warning persists, check whether the browser uses its own
certificate store. Only import the verified root as an authority.

## Remove trust

When retiring a trial, replacing the CA or responding to a suspected compromise, remove the old root from every store you used.
Match the recorded fingerprint first. In Keychain Access delete the certificate from the login keychain.
On Windows use `certmgr.msc` under **Trusted Root Certification Authorities → Certificates**.
On Debian or Ubuntu remove `/usr/local/share/ca-certificates/privatebox-root.crt` and run `sudo update-ca-certificates --fresh`.
Restart browsers. If you rebuild PrivateBox, verify the new fingerprint from the console before trusting it.
