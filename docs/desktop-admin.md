# COLDWIRE desktop panel

[Русский](ru/desktop-admin.md)

Use the desktop panel to install or manage a COLDWIRE relay. It uses the same operator folder as the [command-line panel](access-panel.md). Open the folder that contains `operator.json`, `devices.json`, and the operator keys. Keep the folder private.

## Open the app

| Platform | Package | Start |
| --- | --- | --- |
| Windows x64 | `COLDWIRE-Admin-Windows-x86_64.zip` | Extract the whole ZIP and open `COLDWIRE-Admin.exe`. |
| Ubuntu or Debian x64 | `COLDWIRE-Admin-Linux-amd64.deb` | Run `sudo apt install ./COLDWIRE-Admin-Linux-amd64.deb` and open **COLDWIRE Admin** from the app menu. |
| macOS | ZIP containing `COLDWIRE-Admin.app` | Choose the archive for your CPU and extract the app. Preview builds use ad hoc signing. Managed Macs may require a notarized build. |

Running from source requires Python 3.10 or later, Tk and the dependencies in `requirements-deploy.txt`. Run `python desktop_admin.py` from the repository. On Ubuntu and Debian, Tk is in the `python3-tk` package. OpenSSH is required for generating the operator key and opening an interactive SSH session. A source install also needs Go on the operator computer unless a built SPA executable is already in `dist`.

The desktop interface is in Russian. The names below match the buttons and sections in the app.

## Install a relay or open an existing one

1. In **Узлы A и B**, click **Новая установка**. Enter the SSH address, login and password for both servers. Append `:port` to an IPv4 address if SSH uses a port other than 22.
2. Choose a new operator folder. Compare each SSH fingerprint shown by the app with the server's fingerprint before confirming. The panel asks before it sends the corresponding password.
3. Use **Проверить узлы** after setup. To use an existing installation, click **Открыть папку оператора**. Open **SSH на A** or **SSH на B** to start a terminal. The connection to B goes through A.

For older installations with pilot SPA and a Docker exit, use **Перенести B на systemd**. Once it starts, verify SSH and an existing VPN profile within ten minutes. Use **Подтвердить** after those checks or **Откатить** to restore the previous configuration. New installations use native AmneziaWG on B.

## Issue a profile and manage access

- In **Пользователи**, click **Добавить устройство**, enter the user and device names, then choose where to save the `.vpn` file. Canceling the save dialog cancels device creation. The user and device names can use Latin letters, digits, hyphens and underscores.
- Use **Импорт .vpn** to enroll a peer already on B. If the administrator export lacks client data, the app asks for its matching client export. A second copy of an existing local export can be saved from **Файлы и копии**.
- To disable access, select a row and click **Отозвать устройство** or **Отозвать всё у пользователя**. The first action affects one device. The second revokes every device registered to that user.
- If an export fails after registration, open **Файлы и копии** and copy the profile from the operator folder. That file is ready to use.

## Backups and files

Use **Создать копию A и B** to save an encrypted archive of the relay and operator folder. Keep the recovery key separately. Windows can protect the key for the current Windows account or with a passphrase. Choose the passphrase option for recovery on another machine.

Use **Открыть архив…** to verify a backup, restore an operator folder, export both node payloads or save a portable recovery key. Recover into a new private folder. The panel exports node payloads for use by the [node recovery command](access-panel.md). It can open the restored operator folder directly.

Select a row in **Файлы и копии** to copy it to a destination folder or delete the local file. Deleting a profile file leaves the device registered. Use **Пользователи** to revoke access.

In **Маршруты**, choose the output folder and generate both `ru-direct` and `ru-services`. The app can compare the new lists with a previous pair. When network sources are unavailable, it can use the bundled snapshot. Import the generated files into the VPN client. [How the lists work](lists.md)

## Build a package

Install Go and run the following commands on the target OS.

```sh
python -m pip install -r requirements-desktop-build.txt
python scripts/package_desktop.py generated/desktop
```

Build the Linux package on Ubuntu 22.04 to keep the runtime compatible with its glibc. A headless Linux machine needs `xvfb-run -a` for the launch test. The script writes the package, its SHA-256 and a launch report next to each other.

On Intel macOS, set `OPENSSL_STATIC=1` and `OPENSSL_DIR="$(brew --prefix openssl@3)"` and pass `--no-binary cryptography` to the pip command. This requires Homebrew OpenSSL and Rust. The static build keeps the app's cryptography extension independent of the OpenSSL library bundled with Python.
