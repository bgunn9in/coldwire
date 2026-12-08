# COLDWIRE desktop panel

[Русский](ru/desktop-admin.md)

Use COLDWIRE Admin to set up a relay or manage an existing installation. The app opens the same operator folder as the [command-line panel](access-panel.md). Keep this folder private. It contains the operator keys along with `operator.json` and `devices.json`.

## Open the app

| Platform | Package | Start |
| --- | --- | --- |
| Windows x64 | `COLDWIRE-Admin-Windows-x86_64.zip` | Extract the whole ZIP and open `COLDWIRE-Admin.exe`. |
| Ubuntu or Debian x64 | `COLDWIRE-Admin-Linux-amd64.deb` | Run `sudo apt install ./COLDWIRE-Admin-Linux-amd64.deb` and open **COLDWIRE Admin** from the app menu. |
| macOS on Apple Silicon | `COLDWIRE-Admin-macOS-arm64.zip` | Extract `COLDWIRE-Admin.app`. Preview builds use ad hoc signing. Managed Macs may require a notarized build. |

Running from source requires Python 3.10 or later, Tk and the dependencies in `requirements-deploy.txt`. Run `python desktop_admin.py` from the repository. On Ubuntu and Debian, Tk is in the `python3-tk` package. OpenSSH is required for generating the operator key and opening an interactive SSH session. A source install also needs Go on the operator computer unless a built SPA executable is already in `dist`.

The desktop interface is in Russian. The panel follows the system's light or dark appearance. Hover over a control or reach it with Tab to read its hint.

## Install a relay or open an existing one

1. In **Узлы A и B**, click **Новая установка**. Enter the SSH address, login and password for both servers. Append `:port` to an IPv4 address if SSH uses a port other than 22.
2. Choose a new operator folder. Compare the SSH fingerprints shown in the app with the ones from the providers' consoles. The app asks for confirmation before sending the SSH passwords.
3. Use **Проверить узлы** after setup, then import `client1.vpn` from the operator folder into the VPN client. Connect and check the public IPv4. A site reached through the tunnel should see B's address.

During setup, the panel shows the current step and how long it has been running. It marks SSH fingerprints that need your confirmation. If setup fails, the panel shows which step failed and keeps the previous steps in the journal.

To manage an existing installation, click **Открыть папку оператора**. **SSH на A** and **SSH на B** open a terminal. The connection to B goes through A. After checking both nodes, you can save the SSH and firewall status with **Сохранить отчёт**. The report contains the node roles and their status.

For older installations with pilot SPA and a Docker exit, use **Перенести B на systemd**. Once it starts, verify SSH and an existing VPN profile within ten minutes. Use **Подтвердить** after those checks or **Откатить** to restore the previous configuration. New installations use native AmneziaWG on B.

## Check ports on A and B

Open **Узлы A и B** and choose **Проверить порты…**. The panel checks the saved SSH ports and any additional TCP ports you enter. It connects from your computer using the current network and any existing SPA lease. A timeout is shown as **Нет ответа**.

The results also show the addresses of TCP and UDP sockets on each node. The panel reads B through A over SSH. A's AmneziaWG forwarding comes from the active relay rules and may have no listening socket on A. The UDP rows describe sockets and forwarding rules. The TCP result column applies to the selected TCP ports.

## Replace A or B

Open **Nodes A and B** and choose the node to replace. Enter the SSH details for a clean server and choose a new operator folder. Confirm the SSH fingerprint against your provider's console. Keep both existing servers online during the operation.

After replacing A, import the updated `.vpn` files from the new operator folder. For profiles you saved elsewhere, use **Import .vpn** with the existing device name to export an updated copy. Replacing B preserves the AmneziaWG server key and peer addresses, so existing COLDWIRE profiles work with the same A.

The desktop and console panels use the same procedure. [Requirements and rollback](access-panel.md#replace-a-or-b)

## Issue a profile and manage access

- In **Пользователи**, click **Добавить устройство**, enter the user and device names, then choose where to save the `.vpn` file. Canceling the save dialog cancels device creation. The user and device names can use Latin letters, digits, hyphens and underscores.
- Use **Импорт .vpn** to enroll a peer already on B. If the administrator export lacks client data, the app asks for its matching client export. If the app rejects a malformed file, export a fresh copy from the VPN client.
- To disable access, select a row and click **Отозвать устройство** or **Отозвать всё у пользователя**. The first action affects one device. The second revokes every device registered to that user.
- If another file appears at the chosen path while the device is being registered, the app keeps the issued profile in the operator folder. Open **Файлы и копии** and copy it to a different directory.

## Backups and files

Use **Создать копию A и B** to save an encrypted archive of the relay and operator folder. Keep the recovery key separately. Windows can protect the key for the current Windows account or with a passphrase. Choose the passphrase option for recovery on another machine.

Use **Открыть архив…** and choose **Проверить** before restoring. Supply the matching recovery key. Choose **Восстановить оператора** to open a recovered operator folder in the app. To make a passphrase-protected copy of the recovery key, choose **Сохранить переносимый ключ**.

**Извлечь файлы A и B** writes both node archives and their checksums. To apply the archives to mounted offline server disks, follow the [server recovery procedure](access-panel.md).

Select a row in **Файлы и копии** to copy it to a destination folder or delete the local file. Deleting a profile file leaves the device registered. Use **Пользователи** to revoke access.

In **Маршруты**, choose the output folder and generate both `ru-direct` and `ru-services`. The app can compare the new lists with a previous pair. When network sources are unavailable, it can use the bundled snapshot. Import the generated files into the VPN client. [How the lists work](lists.md)

## Virtual lab checks

In Ubuntu 22.04 VMs with one vCPU and 1 GiB of RAM, we replaced B from the console and A from the desktop panel. The existing `.vpn` worked after the B switch. The updated profile connected through the new A and carried TCP traffic through the new exit. A rollback timer and a reboot each restored the previous relay configuration and SSH access in separate tests.

The test ran on three Ubuntu 22.04 VMs with one vCPU and 1 GiB of RAM each. The app installed A and B from the operator VM, verified their SSH fingerprints and saved a status report. A newly issued `.vpn` completed an AmneziaWG handshake through A using SPA. After revocation, the test checked that the AWG peers were gone on B and their SPA keys were gone on A.

The run also covered importing a registered peer, copying and deleting profile files, rejecting a malformed import and preserving an existing file during an export conflict. The app made an encrypted backup, saved a portable recovery key and reopened the restored operator folder. Both SSH connections worked with the restored keys. The test unpacked the node archives into prepared offline directories and verified their checksums.

With the bundled snapshot, the panel generated 2,004 legacy Android routes for `ru-direct` and 751 for `ru-services`. Comparing a second run with the first found zero changes.

## Build a package

Install Go and run the following commands on the target OS.

```sh
python -m pip install -r requirements-desktop-build.txt
python scripts/package_desktop.py generated/desktop
```

Build the Linux package on Ubuntu 22.04 to keep the runtime compatible with its glibc. A headless Linux machine needs `xvfb-run -a` for the launch test. The script writes the package, its SHA-256 and a launch report next to each other.

Build the macOS package with ARM64 Python on Apple Silicon.
