![COLDWIRE. Реле AmneziaWG 3.1 с допуском по SPA](assets/coldwire-header.ru.svg)

[English](README.md)

COLDWIRE разворачивает VPN AmneziaWG 3.1 на двух серверах. Клиент запрашивает допуск на входном узле по протоколу Single Packet Authorization (SPA). Входной узел пересылает пакеты AmneziaWG на выходной, где завершается туннель. Сайты, открытые через туннель, видят IP выходного узла.

[Графическая панель](docs/ru/desktop-admin.md) · [Скачать консольную панель](https://github.com/bgunn9in/coldwire/releases) · [Установить VPN-клиент](https://github.com/bgunn9in/COLDWIRE-amnezia-client/blob/feature/spa-admission/docs/spa.ru.md)

В предварительной версии панели появился отчёт о работе узлов A и B. [Скачать сборку](https://github.com/bgunn9in/coldwire/releases/tag/preview-panel-diagnostics-20261128) · [Сохранить отчёт](docs/ru/access-panel.md#отчёт-о-работе-реле)

## Как это устроено

![Клиент запрашивает допуск на A. Узел A пересылает зашифрованный VPN-трафик на B. Прямые маршруты идут через провайдера.](assets/coldwire-topology.ru.svg)

Клиент подтверждает, что у него есть ключ устройства и он может получить ответ на своём публичном IPv4. Узел A на две минуты разрешает этому адресу доступ к реле. Приложение продлевает допуск, пока VPN подключён. Узел A пересылает зашифрованные пакеты через DNAT и SNAT. Узел B принимает их в AmneziaWG и отправляет трафик в интернет. Адреса и сайты из списка исключений клиент открывает через обычное подключение.

Для доступа по SSH панель использует отдельный ключ SPA. Панель входит на A по ключу SSH и подключается к B через A. На внешнем интерфейсе B принимает VPN и SSH с IPv4 узла A.

## Установка

Понадобятся два VPS на amd64 с Ubuntu 22.04, 24.04 или 26.04 LTS либо Debian 12 или 13. На обоих серверах COLDWIRE работает напрямую через systemd, без Docker.

В [графической панели](docs/ru/desktop-admin.md) можно установить релей или открыть готовую папку оператора. Панель работает на Windows, Linux и macOS на Apple Silicon. Для консольного установщика нужны CPython 3.10 или новее и клиент OpenSSH.

1. Скачайте `COLDWIRE-Access-Panel.zip` из самого нового релиза COLDWIRE Admin и распакуйте архив. [Список релизов](https://github.com/bgunn9in/coldwire/releases)
2. Откройте `COLDWIRE-Admin.cmd` в Windows или выполните `bash COLDWIRE-Admin.sh` в Linux. Для новой установки выберите **Install COLDWIRE** и введите IPv4, логин и пароль SSH для каждого VPS. Если SSH работает на другом порту, добавьте к адресу `:порт`.
3. Импортируйте созданный `client1.vpn` в [COLDWIRE Amnezia VPN](https://github.com/bgunn9in/COLDWIRE-amnezia-client/releases/latest). Подключитесь и проверьте, что сайт, открытый через VPN, видит IPv4 узла B.

Из той же панели можно выдавать профили, управлять доступом и делать резервные копии реле. [Руководство по панели](docs/ru/access-panel.md)

Пункт **12 Update split-tunneling lists** обновляет оба файла исключений AmneziaVPN. Генератор можно запустить отдельно на Windows и Linux. [Руководство по спискам исключений](docs/ru/lists.md)

Данные и сторонние компоненты описаны в [списке источников](docs/ru/sources.md). См. также [лицензии](THIRD_PARTY_NOTICES.md).
