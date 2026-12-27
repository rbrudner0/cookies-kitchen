# Cookie’s Kitchen

A shared feeding tracker for Cookie and Lily. Tap a pet’s button after filling their bowl, and everyone can see whether that meal is covered.

## Clone the repository

Use a GitHub account with access to this private repository. With Git installed, run these commands in a terminal and sign in if prompted.

```sh
git clone https://github.com/rbrudner0/cookies-kitchen.git
cd cookies-kitchen
```

You can also choose **Code → Download ZIP** on GitHub. Unzip the download and open a terminal in the folder containing `app.py`.

## Try it on localhost

You need Python 3.9+ and system time zone data. There are no packages to install. Run this command to limit access to the current computer.

```sh
COOKIE_HOST=127.0.0.1 python3 app.py
```

Open **[http://localhost:8765](http://localhost:8765)** on the same computer. Tap **I fed Cookie** or **I fed Lily**, then refresh to see the checkmark stay. Press **Ctrl+C** in the terminal to stop.

To try the admin controls, select **Set up Admin**, choose your time zone, and create a password of at least 12 characters. Set this up before logging meals you want to keep. You can also try feeding without an admin password or phone subscription. The app saves demo meals in `cookie.sqlite` in this copy and sends feeding alerts to a generated ntfy topic.

| Before feeding | After feeding |
| --- | --- |
| ![Cookie and Lily waiting for breakfast](docs/images/before.png) | ![Both breakfast boxes checked](docs/images/after.png) |

## Use it at home

1. Run `python3 app.py` in the project folder on the home server.
2. On the server, open [http://localhost:8765](http://localhost:8765) and select **Set up Admin**. Choose the time zone for the 6 AM and 6 PM meal windows and create your password. If you already set up Admin, sign in with your existing password.
3. On your iPad or Echo Show on the same Wi-Fi, open `http://<server-name-or-LAN-IP>:8765` to record meals.

Anyone who can reach the HTTP address can record a meal. Use a trusted home network and keep port `8765` private.

**Admin and history.** Use `localhost` on the server or the HTTPS address from another device. Select **Admin** and enter your password. Use **Uncheck** to correct a meal or **Feeding logs** to see each pet’s history. Select **Lock** when finished.

**Phone alerts.** The app sends each pet’s name and feeding time to ntfy.sh. To receive alerts, subscribe to the `NTFY_TOPIC` value in `.env.local`. Keep that topic and `cookie.sqlite` private.

<details>
<summary>Existing installs and password recovery</summary>

Existing time zones and admin passwords carry over. A `COOKIE_TZ` setting in the shell or service takes priority over the browser choice. If no time zone is configured, the app uses UTC.

If you forget the password, someone with access to the home server can set a new one with `python3 app.py --set-admin-password`. This keeps feeding history and ends existing admin sessions.

</details>

<details>
<summary>Optional HTTPS setup for Admin</summary>

Install [Caddy 2](https://caddyserver.com/docs/install) on the home server to protect the admin password, session, and feeding logs in transit. The Echo Show can keep its HTTP bookmark on port `8765` for feeding. Use the HTTPS address on port `8443` for Admin.

1. Complete **Set up Admin** on the server first. Stop the current Python process and start it again in Caddy mode from the same project folder. It uses your existing database, admin password, time zone, and ntfy settings.

   ```sh
   python3 app.py --behind-caddy
   ```

2. In a second terminal in the project folder, start Caddy. Replace `kitchen.local` with a hostname or LAN IP that your admin device can already reach for this server. Use that exact name or IP in the HTTPS address.

   ```sh
   COOKIE_HTTPS_HOST=kitchen.local caddy run --config Caddyfile
   ```

3. On the server, run `caddy environ | grep '^caddy.AppDataDir='` as the same user. Transfer only `pki/authorities/local/root.crt` from that directory to the devices you use for Admin. Install and trust that certificate, then open `https://kitchen.local:8443` using your chosen name or IP. On iPad, [enable full trust in Certificate Trust Settings](https://support.apple.com/en-us/102390) after installing the certificate. The Echo Show needs no certificate for its existing HTTP bookmark.

Keep ports `8765` and `8443` on your home network and keep Caddy’s data directory private. To return to the original setup, stop both processes and run `python3 app.py`.

</details>

<details>
<summary>Admin and feeding log screenshots</summary>

![Unlocked dashboard showing the correction buttons, feeding logs and lock](docs/images/admin.png)

| Cookie’s log | Lily’s log |
| --- | --- |
| ![Cookie’s breakfast and dinner records](docs/images/cookie-log.png) | ![Lily’s log showing a corrected dinner entry](docs/images/lily-log.png) |

</details>

## Run the tests

```sh
python3 -m unittest
```

## Contributing

This repository does not accept external contributions, pull requests, pushes, or issues.

## License

[MIT License](LICENSE)
