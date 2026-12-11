# 🛡️ Proxmox Homelab IaC

[![lint](https://github.com/bogdankam41/homelab-iac/actions/workflows/lint.yml/badge.svg)](https://github.com/bogdankam41/homelab-iac/actions/workflows/lint.yml)

Terraform + Ansible для домашней инфраструктуры на Proxmox:

- **AdGuard Home** в LXC-контейнере на **двух** нодах (`envs/pve`, `envs/pve-2`); на `pve-2` контейнер вторым интерфейсом смотрит ещё и в гостевую сеть;
- **k3s-кластер** (1 мастер + 2 воркера) на ноде `pve` (`envs/pve-k3s`) — см. раздел [☸️ k3s-кластер](#️-k3s-кластер);
- **стек мониторинга** (Prometheus + Alertmanager + Grafana) на ноде `pve` (`envs/pve-monitoring`) — см. раздел [📈 Мониторинг](#-мониторинг).

AdGuard: автоматизированное развёртывание в LXC-контейнере на двух Proxmox-нодах. Обе ноды описываются одним модулем и одной ролью Ansible; различаются только данными (клиенты, IP, секреты) в своих `terraform.tfvars`.

## 🌐 Топология

Две площадки, соединённые site-to-site **IPSec-туннелем**:

```
   Квартира 1 (дом)                            Квартира 2
   LAN 192.168.1.0/24                           LAN 192.168.2.0/24
                                                гости 192.168.3.0/24 (VLAN 2)
 ┌────────────────────────────┐  IPSec   ┌──────────────────────────────┐
 │ Proxmox "pve"              │◀────────▶│ Proxmox "pve-2"              │
 │  192.168.1.10              │ туннель  │  192.168.2.10                │
 │                            │          │                              │
 │  LXC adguard-home          │          │  LXC adguard-home (2 NIC)    │
 │   192.168.1.2 (DNS)        │          │   eth0      192.168.2.2 (DNS)│
 │                            │          │   net-guest 192.168.3.2 (DNS)│
 │  VM k3s-master   .1.30     │          └──────────────────────────────┘
 │  VM k3s-worker-1 .1.31     │
 │  VM k3s-worker-2 .1.32     │
 │  VM monitoring   .1.40     │
 └────────────────────────────┘
```

| Параметр            | `pve` (дом)        | `pve-2` (вторая квартира) |
| ------------------- | ------------------ | ------------------------- |
| Proxmox endpoint    | `192.168.1.10:8006`| `192.168.2.10:8006`       |
| Подсеть             | `192.168.1.0/24`   | `192.168.2.0/24`          |
| IP контейнера AGH   | `192.168.1.2`      | `192.168.2.2`             |
| Gateway             | `192.168.1.1`      | `192.168.2.1`             |
| VMID контейнера     | `100`              | `100`                     |
| Веб-панель          | `http://192.168.1.2` | `http://192.168.2.2`    |
| Второй NIC (гости)  | —                  | `192.168.3.2`, VLAN 2     |
| Что ещё на ноде     | k3s, мониторинг    | —                         |

### Гостевая сеть на `pve-2`

У контейнера на `pve-2` два интерфейса: `eth0` в домашней сети (`192.168.2.2`, на нём
default route) и `net-guest` в гостевой (`192.168.3.2`, VLAN 2, с включённым файрволом
Proxmox). Гостевым устройствам нужен только DNS — маршрута в домашнюю сеть у них нет.
Описывается это опциональной переменной модуля `guest_interface` (`envs/pve-2/main.tf`):

```hcl
guest_interface = {
  name        = "net-guest"
  ip          = "192.168.3.2"
  cidr        = 24
  bridge      = "vmbr0"
  vlan_id     = 2
  firewall    = true
  mac_address = "BC:24:11:E1:8D:0A"
}
```

`guest_interface = null` (значение по умолчанию, как на `pve`) — контейнер с одним NIC.
Шлюз второму интерфейсу намеренно не задаётся: default route держит основной.

## 📁 Структура репозитория

```
proxmox/
├── ansible/                       # ЕДИНАЯ роль настройки AdGuard (общая для всех нод)
│   ├── playbook.yml
│   ├── roles/adguard/
│   │   ├── tasks/main.yml         # установка AGH, фикс systemd-resolved (порт 53)
│   │   ├── handlers/main.yml
│   │   └── templates/AdGuardHome.yaml.j2   # конфиг; клиенты — циклом по adguard_clients
│   ├── k3s.yml                    # плейбук кластера: common → server → agents
│   ├── roles/k3s_common/          # подготовка нод (IPv4-preference, swap, guest-agent)
│   ├── roles/k3s_server/          # мастер + выгрузка kubeconfig на Mac
│   ├── roles/k3s_agent/           # воркеры (join по токену мастера)
│   ├── monitoring.yml             # плейбук стека мониторинга
│   ├── roles/monitoring/          # Prometheus + Alertmanager + Grafana (+ snmp/sks/dvrip экспортеры)
│   │   ├── files/sks_exporter.py  # экспортер для коммутаторов SKS3200 без SNMP
│   │   ├── files/dvrip_exporter.py  # экспортер для видеорегистраторов XiongMai (DVRIP)
│   │   └── files/dashboards/      # свои дашборды Grafana (обзор, k3s, температура, коммутаторы, видеонаблюдение)
│   ├── node_exporter.yml          # поставить экспортер на любое устройство
│   ├── roles/node_exporter/       # node_exporter + systemd-юнит
│   ├── keenetic_node_exporter.yml # то же для роутеров Keenetic (Entware)
│   ├── roles/keenetic_node_exporter/  # пакет Entware + свой init-скрипт, только raw
│   ├── blackbox_exporter.yml      # blackbox на хосте в другой сети — пробы оттуда (monitoring_probes[].prober)
│   ├── roles/blackbox_exporter/   # blackbox_exporter + systemd-юнит (стоит и на VM мониторинга)
│   ├── pve_node.yml               # настройка самих нод Proxmox (крышка ноутбука, сон)
│   ├── roles/pve_node/            # logind drop-in + маскировка sleep-таргетов
│   └── inventory/                 # (gitignored) inventory генерирует Terraform
├── modules/
│   ├── adguard_lxc/               # ЕДИНЫЙ модуль: LXC-контейнер + запуск Ansible
│   │   ├── main.tf
│   │   ├── variables.tf
│   │   ├── outputs.tf
│   │   └── versions.tf
│   ├── k3s_cluster/               # QEMU-ВМ из cloud-image + bootstrap k3s через Ansible
│   └── monitoring_vm/             # одна QEMU-ВМ со стеком мониторинга
└── envs/                          # окружения = площадки (свой state у каждой)
    ├── pve/
    │   ├── main.tf                # вызов модуля с топологией ноды pve
    │   ├── providers.tf
    │   ├── variables.tf
    │   ├── outputs.tf
    │   ├── terraform.tfvars.example
    │   └── terraform.tfvars       # (gitignored) реальные секреты + клиенты pve
    ├── pve-2/                      # то же самое для pve-2 (+ второй NIC в гостевую сеть)
    ├── pve-k3s/                    # k3s-кластер на ноде pve (отдельный state)
    └── pve-monitoring/             # стек мониторинга на ноде pve (отдельный state)
```

**Принцип:** логика и структура конфига — общие (модуль + роль). Различия между квартирами — это *данные* в `terraform.tfvars` каждого окружения. Список клиентов у `pve` и `pve-2` разный и таким и должен быть.

## ⚙️ Как это работает

1. Terraform создаёт unprivileged LXC-контейнер (провайдер `bpg/proxmox`).
2. `remote-exec` ждёт готовности SSH в контейнере.
3. `local-exec` запускает Ansible-плейбук (`../../ansible/playbook.yml`, путь резолвится относительно модуля).
4. Ansible ставит AdGuard Home нужной версии (бинарь из GitHub-релиза), освобождает порт 53 у `systemd-resolved`, раскатывает `AdGuardHome.yaml` из шаблона (пароль и клиенты подставляются из переменных).

Ресурсы контейнера и версии — дефолты модуля `adguard_lxc`, переопределяются в окружении:

| Параметр          | Значение по умолчанию                                    |
| ----------------- | -------------------------------------------------------- |
| `memory_mb`       | `256` (AdGuard в простое ест ~150 MiB)                     |
| `swap_mb`         | `512`                                                      |
| `disk_size`       | `8` GiB, датастор `local-lvm`                              |
| `os_template`     | `ubuntu-26.04-standard_26.04-1_amd64.tar.zst`              |
| `adguard_version` | `v0.107.79` — пришпилена намеренно                         |

Апгрейд/откат AdGuard — это смена `adguard_version` + `tofu apply`: роль сравнивает
версию установленного бинаря с запрошенной и переустанавливает его только при
расхождении, контейнер при этом не пересоздаётся.

## 🛠️ Быстрый старт

Требуется: `terraform` / `tofu` (>= 1.6), `ansible`, SSH-ключ с доступом к контейнеру, доступ к Proxmox API.

```bash
cd envs/pve            # или envs/pve-2

cp terraform.tfvars.example terraform.tfvars
# отредактируйте terraform.tfvars: пароли, хэш, список клиентов

terraform init
terraform plan
terraform apply
```

Панель будет доступна по адресу из output `adguard_web_interface`.

### Bcrypt-хэш пароля веб-панели

```bash
htpasswd -B -n -b bogdan 'ВАШ_ПАРОЛЬ'   # взять часть после "bogdan:"
```

### Добавить/изменить клиента

Отредактируйте `adguard_clients` в `terraform.tfvars` нужного окружения и выполните `terraform apply`. Никакие `.tf`-файлы и шаблоны трогать не нужно.

## 🔐 Секреты и состояние

`terraform.tfvars` (секрет токена Proxmox, bcrypt-хэш, пароль Grafana, токен Telegram) и `terraform.tfstate` (содержит секреты в открытом виде) **не** коммитятся в git — они в `.gitignore`.

**Аутентификация в Proxmox — API-токен во всех четырёх окружениях.** `providers.tf` собирает его из двух переменных:

```hcl
api_token = "${var.proxmox_user}=${var.proxmox_password}"
```

То есть `proxmox_user` — это **полный идентификатор токена** `user@realm!tokenid`, а `proxmox_password` — его секрет (uuid). Токен создаётся в `Datacenter → Permissions → API Tokens`; для k3s и мониторинга используется `terraform@pve!terraform` с правами Administrator на ноде.

> В `envs/pve` и `envs/pve-2` у переменной `proxmox_user` остался дефолт `root@pam` — со времён парольной аутентификации. Его обязательно нужно переопределить в `terraform.tfvars` полным `root@pam!<tokenid>` (или отдельным токеном), иначе строка токена будет невалидной.

Провайдер дополнительно ходит на ноду **по SSH** (`ssh { username = "root" }`) — часть операций уровня ноды через API не делается. Ключ берётся из `ssh_key_path`.

Что ещё стоит сделать:

1. Для шифрования секретов в репозитории рассмотреть **SOPS + age**.
2. `terraform.tfstate` и `*.tfvars` уже в `.gitignore`; `.terraform.lock.hcl` намеренно коммитится (фиксирует версию провайдера).

## ✅ Проверки (CI)

Workflow [`lint`](.github/workflows/lint.yml) запускается на каждый PR и на push в `main`. Он только статический: к Proxmox не ходит и секретов не требует.

| Джоба | Что проверяет |
| ----- | ------------- |
| OpenTofu | `tofu fmt -check -recursive`; `tofu init -backend=false` + `tofu validate` в каждом `envs/*` и `modules/*` (в envs — с `-lockfile=readonly`, так что устаревший lock-файл валит CI); `tflint --recursive` с пресетом `recommended` ([`.tflint.hcl`](.tflint.hcl)) |
| Ansible | `ansible-lint` по всем плейбукам и ролям — все правила, кроме opt-in ([`.ansible-lint`](.ansible-lint)); коллекции ставятся из [`ansible/requirements.yml`](ansible/requirements.yml) |

Экшены закреплены по commit SHA, токен у workflow только на чтение. Локально то же самое:

```bash
tofu fmt -check -recursive
tflint --init && tflint --recursive
ansible-galaxy collection install -r ansible/requirements.yml && ansible-lint
```

## 💻 Ноды Proxmox

Обе ноды — ноутбуки. По умолчанию systemd-logind при закрытии крышки делает `suspend`, причём и от сети тоже: нода засыпает вместе со всеми гостями и просыпается, только когда крышку откроют. Роль [`pve_node`](ansible/roles/pve_node) это отключает:

- drop-in `/etc/systemd/logind.conf.d/lid.conf` — `HandleLidSwitch`, `HandleLidSwitchExternalPower` и `HandleLidSwitchDocked` = `ignore` (`pve_node_lid_action`). Сам `logind.conf` не трогается, так что обновления пакетов его не перетрут; logind перечитывает конфиг по SIGHUP, сессии не рвутся;
- маскирует `sleep`/`suspend`/`hibernate`/`hybrid-sleep`/`suspend-then-hibernate.target` (`pve_node_mask_sleep`), чтобы ноду не усыпило уже ничто.
- ставит `kexec-tools` и `/usr/local/sbin/kexec-reboot` (`pve_node_kexec_reboot`). BIOS `pve-2` с закрытой крышкой не проходит POST, и после обычного `reboot` нода остаётся выключенной, пока крышку не откроют; настройки на этот случай в BIOS нет. `kexec-reboot` грузит самое новое `/boot/vmlinuz-*-pve` (или версию из аргумента) с текущим cmdline и делает `systemctl kexec`, минуя прошивку. Просто `systemctl kexec` не работает: он ищет записи systemd-boot, а ноды грузятся через GRUB. Перезагрузку из веб-интерфейса Proxmox и пропадание питания это не покрывает — там по-прежнему нужна открытая крышка.

```bash
ansible-playbook -i '192.168.1.10,' -u root \
  --private-key ~/.ssh/private-key-ed25519 ansible/pve_node.yml
ansible-playbook -i '192.168.2.10,' -u root \
  --private-key ~/.ssh/private-key-ed25519 ansible/pve_node.yml
```

Проверить: `busctl get-property org.freedesktop.login1 /org/freedesktop/login1 org.freedesktop.login1.Manager HandleLidSwitch HandleLidSwitchExternalPower` — оба `"ignore"`.

С закрытой крышкой ноутбук греется чуть сильнее: часть тепла уходит через клавиатуру. У `pve-2` (XPS 13 9365) вентилятора нет совсем, охлаждение пассивное, поэтому она заметно горячее `pve` даже без нагрузки. Если `HighTemperature` начнёт срабатывать, крышку лучше держать открытой.

## 📝 Заметки

- Провайдер `bpg/proxmox` закреплён на `0.66.1`. Для обновления: `tofu init -upgrade` в окружении, затем `tofu providers lock -platform=linux_amd64 -platform=darwin_arm64` (иначе в lock-файле останутся хэши только для платформы, на которой делали init, и CI на Linux упадёт) и проверить план.
- Публичный SSH-ключ задаётся дефолтом в `variables.tf` (`ssh_public_keys`) — при необходимости переопределяется в `terraform.tfvars`.
- `insecure = true` — из-за самоподписанного сертификата Proxmox в LAN.

---

## ☸️ k3s-кластер

Учебный кластер на ноде `pve`: 1 control-plane + 2 воркера, по 2 vCPU и 30 GB диска, Ubuntu 24.04 cloud-image. RAM задаётся на ноду (`memory_mb` внутри `master`/`workers`), общий `memory_mb` модуля — фоллбэк для тех, кто своё значение не указал.

| Узел           | VMID | IP             | RAM     | MAC                 |
| -------------- | ---- | -------------- | ------- | ------------------- |
| `k3s-master`   | 200  | 192.168.1.30   | 4096 MB | `BC:24:11:A0:30:30` |
| `k3s-worker-1` | 201  | 192.168.1.31   | 4096 MB | `BC:24:11:A0:30:31` |
| `k3s-worker-2` | 202  | 192.168.1.32   | 4096 MB | `BC:24:11:A0:30:32` |

DNS нодам раздаётся через cloud-init и указывает на AdGuard (`192.168.1.2`): запросы
кластера фильтруются и видны в query log. Роутер был только bootstrap-резолвером —
на первом развёртывании, пока на AdGuard ещё нельзя было полагаться.

Ставится стоковый k3s (Traefik + ServiceLB + local-path). Изменить набор — через `k3s_server_args` (например `["--disable", "traefik,servicelb"]`).

### Как это работает

1. Terraform скачивает Ubuntu cloud-image на ноду (`proxmox_virtual_environment_download_file`) и создаёт из него 3 ВМ с cloud-init (статические IP, SSH-ключ, пользователь `ubuntu`).
2. `remote-exec` на каждой ВМ ждёт `cloud-init status --wait`.
3. Terraform генерирует `ansible/inventory/k3s.ini` и запускает `ansible/k3s.yml`.
4. Ansible готовит ноды, ставит k3s server на мастере, забирает node-token и подключает воркеры, затем кладёт kubeconfig на Mac в `~/.kube/homelab-k3s` (адрес сервера подменён на IP мастера, контекст назван `homelab-k3s`).

### Перед первым apply

- **Зарезервировать MAC-адреса на роутере** (Keenetic) с политикой, разрешающей интернет. Новый случайный MAC попадает в ограниченный профиль без WAN — установка k3s тогда падает на скачивании.
- Убедиться, что `192.168.1.30–32` свободны и вне DHCP-пула.
- API-токен Proxmox с правами Administrator на ноде `pve` (тот же, что используется для AdGuard).

### Запуск

```bash
cd envs/pve-k3s
cp terraform.tfvars.example terraform.tfvars   # вписать секрет API-токена
tofu init
tofu plan
tofu apply
```

После этого:

```bash
export KUBECONFIG=~/.kube/homelab-k3s
kubectl get nodes -o wide
```

### Полезные ручки

- `k3s_channel` / `k3s_version` — канал (`stable`) или точная версия (`v1.31.5+k3s1`). Ansible переустанавливает k3s только когда версия или флаги реально изменились (сигнатура в `/etc/k3s-install.signature`).
- `qemu_agent_enabled` (модуль) — на первом apply обязательно `false`, иначе Terraform ждёт агента, которого в образе ещё нет. Ansible ставит пакет, но **не стартует** его: пока у ВМ нет `agent=1`, Proxmox не подключает virtio-канал `org.qemu.guest_agent.0`, а юнит к нему привязан. Чтобы включить агента потом: `qemu_agent_enabled = true` → `tofu apply` → перезагрузить ВМ (`qm reboot 200 201 202`) — канал появится, и systemd поднимет уже включённый сервис сам.
- Правки в ролях `k3s_*` или в плейбуке → повторный `tofu apply` перезапускает Ansible **без** пересоздания ВМ.
- Изменение RAM/CPU — это in-place update конфига ВМ: Ansible не перезапускается, но QEMU видит новый объём только после stop/start (провайдер перезапускает сам, иначе `qm reboot <vmid>`). Делать по одной ноде, чтобы поды успевали переезжать.
- Снести кластер целиком: `tofu destroy` в `envs/pve-k3s` (на AdGuard это не влияет — у окружений отдельные state).

---

## 📈 Мониторинг

Одна ВМ на ноде `pve` со всем стеком: **Prometheus** (сбор + правила алертов), **Alertmanager** (доставка), **Grafana** (дашборды) и **node_exporter** (метрики самой ВМ).

| Параметр   | Значение                              |
| ---------- | ------------------------------------- |
| VMID       | `210`                                 |
| IP         | `192.168.1.40`                        |
| MAC        | `BC:24:11:A0:30:40`                   |
| RAM / vCPU | 3072 MB / 2                           |
| Диск       | 32 GB (на нём лежит TSDB Prometheus)  |
| Grafana    | `http://192.168.1.40:3000`            |
| Prometheus | `http://192.168.1.40:9090`            |
| Alertmanager | `http://192.168.1.40:9093`          |
| DNS        | `192.168.1.2` (AdGuard)               |

### ➕ Добавить новое устройство

Ровно как клиенты AdGuard: правится **только** `terraform.tfvars`, `.tf`-файлы и шаблоны трогать не нужно.

1. Поставить на устройство экспортер — плейбук [`ansible/node_exporter.yml`](ansible/node_exporter.yml) ставит `node_exporter` на любой Linux-хост (бинарь из GitHub-релиза + systemd-юнит, слушает `:9100`). Запускается из корня репозитория:

   ```bash
   # k3s-ноды — через inventory, сгенерированный Terraform
   ansible-playbook -i ansible/inventory/k3s.ini ansible/node_exporter.yml

   # ноды Proxmox (Debian, вход root); pve-2 — через IPSec-туннель
   ansible-playbook -i '192.168.1.10,' -u root \
     --private-key ~/.ssh/private-key-ed25519 ansible/node_exporter.yml
   ansible-playbook -i '192.168.2.10,' -u root \
     --private-key ~/.ssh/private-key-ed25519 ansible/node_exporter.yml

   # LXC с AdGuard (вход root)
   ansible-playbook -i '192.168.1.2,' -u root \
     --private-key ~/.ssh/private-key-ed25519 ansible/node_exporter.yml

   # произвольный хост с обычным пользователем и sudo
   ansible-playbook -i '192.168.1.50,' -u ubuntu \
     --private-key ~/.ssh/private-key-ed25519 ansible/node_exporter.yml
   ```

   Плейбук идемпотентен: повторный запуск ничего не меняет, а смена `node_exporter_version` переустанавливает бинарь. Проверить: `curl -s http://<ip>:9100/metrics | head`.

2. Добавить его в `monitoring_targets` в `envs/pve-monitoring/terraform.tfvars`:

   ```hcl
   monitoring_targets = [
     { name = "pve",    address = "192.168.1.10:9100", labels = { role = "hypervisor" } },
     { name = "nas",    address = "192.168.1.50:9100" },
     # устройство со своим экспортером — в отдельный job:
     { name = "router", address = "192.168.1.1:9100", job = "network" },
   ]
   ```

   | Поле      | Обязательно | Смысл                                                    |
   | --------- | ----------- | -------------------------------------------------------- |
   | `name`    | да          | имя в Grafana и в тексте алертов                          |
   | `address` | да          | `host:port` экспортера (`node_exporter` слушает `:9100`)  |
   | `job`     | нет         | scrape job; по умолчанию `node`                           |
   | `labels`  | нет         | дополнительные метки (`{ role = "k3s" }`)                 |

3. `tofu apply` — Terraform перезапустит Ansible, ВМ **не** пересоздаётся.

Проверить результат: `http://192.168.1.40:9090/targets` — все цели должны быть `UP`. Цель в состоянии `DOWN` обычно значит, что на устройстве не поднят экспортер (шаг 1) или порт закрыт файрволом.

Устройства одного job лежат в отдельном файле `/etc/prometheus/targets/<job>.json` (file_sd), поэтому добавление устройства в существующий job Prometheus подхватывает сам, даже без перезагрузки конфига. Новый `job` добавляет scrape-конфиг в `prometheus.yml` → роль шлёт Prometheus SIGHUP (reload, без простоя).

### 📡 Роутеры Keenetic

На роутерах с Entware (USB-накопитель) `node_exporter` ставится пакетом из фида Entware — бинарь под aarch64 там уже собран. Python на KeeneticOS нет, поэтому роль [`keenetic_node_exporter`](ansible/roles/keenetic_node_exporter) работает только через `raw`:

```bash
ansible-playbook -i '192.168.1.1,' -u root \
  --private-key ~/.ssh/private-key-ed25519 ansible/keenetic_node_exporter.yml
```

- Скрипт из пакета (`S99node_exporter`) запускает экспортер без флагов, то есть **на всех интерфейсах, включая WAN**. Роль заменяет его своим: `--web.listen-address=<LAN-IP>:9100`, и проверяет, что на `0.0.0.0:9100` никто не слушает. `opkg upgrade` возвращает скрипт из пакета — после обновления плейбук нужно прогнать ещё раз.
- Включены только коллекторы, которые имеют смысл на роутере: CPU, память, PSI, трафик интерфейсов и их состояние (`netclass`), conntrack, USB-диск, температура SoC (`thermal_zone` — `hwmon` у Keenetic нет).
- USB-диск смонтирован дважды (`/opt` и `/tmp/mnt/<uuid>`), `/tmp/mnt` исключён — иначе каждый алерт по диску приходил бы дважды.
- Экспортер запускается через `nohup`: стартовавший из SSH-сессии процесс иначе умирает вместе с ней.

Роутер без USB (Entware ставить некуда) так не снять — для него остаётся SNMP или ping-проба.

### 🔔 Алерты

Встроенные правила: `InstanceDown` (цель не отвечает 5 мин), `HighCpuUsage`, `HighMemoryUsage`, `HypervisorMemoryFull`, `HypervisorMemoryPressure`, `LowDiskSpace`, `HighTemperature` (см. [🌡️ Температура](#️-температура)), а при заданных `monitoring_pve_nodes` — `GuestDown` и `PveStorageFull` (см. [🖥️ Proxmox и гости](#️-proxmox-и-гости)), при заданных коммутаторах — `SwitchPortFlapping`, `SwitchPortErrors`, `SwitchHighCpu`, `SwitchHighTemperature` (см. [🔌 Коммутаторы](#-коммутаторы)), при заданных регистраторах — `CameraOffline`, `CameraNotRecording`, `CameraStreamUnstable`, `DvrRecordingStalled`, `DvrDiskProblem`, `DvrArchiveShort`, `DvrAlarmFeedDown`, `CameraMotion` (см. [📹 Видеорегистратор](#-видеорегистратор)). Пороги правятся из tfvars:

```hcl
alert_thresholds = {
  alert_disk_threshold = "90"   # по умолчанию 85%
  alert_cpu_for        = "15m"  # по умолчанию 10m
  alert_temp_threshold = "90"   # по умолчанию 85 °C
}
```

**Память гипервизоров.** Цели с `role = "hypervisor"` в `HighMemoryUsage` не входят: ВМ с фиксированной RAM держат ноду у 90% постоянно — это доля выделенной гостям памяти, а не нехватка. Для них два своих правила: `HypervisorMemoryFull` (critical, занято больше `alert_hypervisor_memory_threshold`, 97%, дольше 5 мин — вот-вот придёт OOM killer и убьёт ВМ) и `HypervisorMemoryPressure` (задачи ждут память больше `alert_memory_pressure_threshold`, 10% времени, по PSI дольше 10 мин — гостей уже ужимает ballooning или выталкивает в своп). Здоровая нагруженная нода держит PSI около 1%. Метку роли меняет `alert_hypervisor_role`.

Доставка — Telegram; пока `telegram_bot_token` пустой, алерты считаются и видны в UI, но никуда не уходят:

```hcl
telegram_bot_token = "123456:ABC..."
telegram_chat_id   = "987654321"
```

Совсем выключить правила — `alerts_enabled = false`.

### 🖥️ Proxmox и гости

Не на каждого гостя можно поставить node_exporter (Home Assistant OS, например), поэтому уровень гипервизора снимается отдельно — **prometheus-pve-exporter** на ВМ мониторинга ходит в API обеих нод и отдаёт по ноде и по каждой VM/CT статус, CPU, RAM, диск, сеть и uptime. Новый гость появляется в метриках сам, без правок в репозитории; node_exporter внутри гостя остаётся для детальных метрик.

Ноды не в кластере, поэтому на каждой — свой read-only токен:

```bash
pveum user add prometheus@pve --comment "pve_exporter (read-only)"
pveum acl modify / --users prometheus@pve --roles PVEAuditor
pveum user token add prometheus@pve monitoring --privsep 0   # печатает секрет
```

Секреты — в `envs/pve-monitoring/terraform.tfvars`:

```hcl
monitoring_pve_nodes = [
  { name = "pve",   address = "192.168.1.10", token_id = "prometheus@pve!monitoring", token_secret = "…" },
  { name = "pve-2", address = "192.168.2.10", token_id = "prometheus@pve!monitoring", token_secret = "…" },
]
```

Экспортер один на все ноды и слушает только `127.0.0.1:9221`: Prometheus передаёт ноду в `?target=`, а её учётку — в `?module=` (по модулю на ноду в `/etc/pve_exporter/pve.yml`). У job `pve` `instance` — имя ноды, а метка `name` — имя гостя из `pve_guest_info`, на этом построен дашборд «Proxmox via Prometheus» ([10347](https://grafana.com/grafana/dashboards/10347)):

```hcl
grafana_dashboards = [
  # …
  { name = "proxmox", gnet_id = 10347, revision = 5 },
]
```

Алерты: `GuestDown` — гость с `onboot=1` не запущен (выключенные намеренно не шумят), `PveStorageFull` — пул хранилища (в том числе thin-pool `local-lvm`, которого не видно в метриках файловых систем) заполнен выше `alert_disk_threshold`.

### 🔌 Коммутаторы

Два коммутатора домашней площадки, у каждого свой способ съёма:

| | `core-switch` (`192.168.1.3`) | `poe-switch` (`192.168.1.4`) |
| --- | --- | --- |
| Железо | L3, 8×SFP+ 10G, Realtek RTL8390, CLI в стиле Cisco | SKS3200-8E2X-P: 8×2.5G PoE + 2×10G SFP+, только веб |
| Как снимается | SNMPv2c → **snmp_exporter**, job `snmp` | JSON API веб-интерфейса → **sks_exporter**, job `sks` |
| Метрики | порты (IF-MIB: трафик в байтах, ошибки, линк, скорость), uptime, CPU и RAM (vendor MIB) | температура, линк и скорость портов, пакеты и битые пакеты, состояние членов LAG |

Связаны они `Port-Channel1` (LACP, порты 3+5 на `core-switch` ↔ 9+10 на `poe-switch`).

**SNMP на коммутаторе** включается руками (только чтение, отвечает только ВМ мониторинга) и сохраняется в startup-config:

```text
config
snmp-server enable
snmp-server community ro 0 <случайная строка>
snmp-server securityip enable
snmp-server securityip 192.168.1.40
end
write
```

Community — в `terraform.tfvars`:

```hcl
monitoring_snmp_targets = [
  { name = "core-switch", address = "192.168.1.3", community = "…",
    modules = ["system", "if_mib", "dcn_switch"], labels = { role = "switch", site = "home" } },
]
```

`modules` — модули snmp_exporter, которые опрашиваются за один скрейп (по умолчанию `system` + `if_mib` из стокового `snmp.yml` релиза). `dcn_switch` — свой модуль в `templates/snmp_homelab.yml.j2`: CPU и память из private MIB (enterprise 63563, раскладка как у DCN), OID сверены с `show cpu usage` / `show memory usage`. Экспортер один на все устройства и слушает `127.0.0.1:9116`; у каждого устройства своя `auth` с его community.

**SKS3200 без SNMP.** В прошивке SNMP нет совсем, но веб-интерфейс работает поверх JSON API (`status.json`, `port_statistics.json`, `port_trunk_cfg.json`). [`files/sks_exporter.py`](ansible/roles/monitoring/files/sks_exporter.py) логинится так же, как браузер, держит сессию и перелогинивается, когда она истекает; веб-сессию пользователя он не выбивает. Только stdlib Python, слушает `127.0.0.1:9117`:

```hcl
monitoring_sks_switches = [
  { name = "poe-switch", address = "192.168.1.4", username = "admin", password = "…",
    labels = { role = "switch", site = "home" } },
]
```

API считает только пакеты, без байтов: трафик в байтах по аплинку виден на `Port-Channel1` у `core-switch`.

Скрейп у обоих job — раз в 30 с (`monitoring_switch_scrape_interval`): CPU у коммутаторов слабые. Недоступный коммутатор даёт `up == 0` и общий `InstanceDown`. Свои алерты: `SwitchPortFlapping` (больше `alert_switch_flaps` смен линка за 15 мин), `SwitchPortErrors` (больше `alert_switch_errors` битых пакетов за 15 мин), `SwitchHighCpu` (CPU за 5 мин выше `alert_cpu_threshold`), `SwitchHighTemperature` (плата выше `alert_switch_temp_threshold`, 70 °C).

### 📹 Видеорегистратор

`nvr` (`192.168.1.5`) — сетевой регистратор на прошивке XiongMai (веб-интерфейс NETSurveillance, приложение XMeye), к нему подключены IP-камеры. SNMP в прошивке нет, но её родной протокол DVRIP (JSON поверх TCP 34567, им же ходит XMeye) после логина отдаёт состояние каналов и дисков. [`files/dvrip_exporter.py`](ansible/roles/monitoring/files/dvrip_exporter.py) логинится так же, держит сессию и шлёт keepalive каждые 15 с: молчащую сессию регистратор закрывает примерно через 40 с, а логин на каждом скрейпе засорял бы его журнал. Только stdlib Python, слушает `127.0.0.1:9118`, job `dvr`:

```hcl
monitoring_dvr_recorders = [
  { name = "nvr", address = "192.168.1.5", username = "admin", password = "…",
    labels = { role = "nvr", site = "home" } },
]
```

| Метрика | Откуда | Что значит |
| --- | --- | --- |
| `dvr_channel_connected`, `dvr_channel_video_loss` | `NetWork.ChnStatus`, `WorkState` | регистратор получает поток с камеры; пустые каналы (`NoConfig`) не экспортируются |
| `dvr_channel_recording`, `dvr_channel_bitrate_bits` | `WorkState` | канал пишется сейчас; битрейт потока |
| `dvr_channel_motion` | `WorkState` + подписка на тревоги | движение (`VideoMotion` или детекция человека камерой `appEventHumanDetectAlarm`) сейчас или с прошлого скрейпа |
| `dvr_channel_video_blind` | `WorkState` | детектор закрытия объектива (снимок раз в 30 с) |
| `dvr_channel_alarm_starts_total{event}` | подписка на тревоги | сколько раз тревога (`VideoMotion`, …) началась с запуска экспортера |
| `dvr_channel_alarm_last_seen_timestamp_seconds{event,started}` | подписка на тревоги | последний эпизод тревоги: `started` — его начало по часам регистратора, значение — когда тревога была активна в последний раз |
| `dvr_alarm_feed_up` | подписка на тревоги | подписка подключена |
| `dvr_disk_size_bytes`, `dvr_disk_free_bytes`, `dvr_disk_status`, `dvr_disks` | `StorageInfo` (фоновый опрос) | разделы дисков; свободно 0 — норма, перезапись включена |
| `dvr_last_record_age_seconds` | `StorageInfo` + часы регистратора (фоновый опрос) | сколько прошло с конца самого свежего видео — на момент последнего удачного опроса |
| `dvr_archive_depth_seconds` | `StorageInfo` (фоновый опрос) | от самой старой записи до самой новой |
| `dvr_channel_record_breaks`, `dvr_channel_record_gap_seconds` | `OPFileQuery` (фоновый опрос) | внеплановые разрывы записи канала за последний час и сколько секунд за час нет файлов |
| `dvr_storage_poll_timestamp_seconds` | фоновый опрос | когда опрос диска и архива последний раз удался |
| `dvr_request_timeouts_total{session}` | экспортер | запросы, на которые регистратор не ответил вовремя: `scrape`, `storage`, `alarms` |

Метка камеры `title` — название канала из самого регистратора, `channel` — его номер. Времена записей регистратор отдаёт по своим локальным часам, поэтому возраст последней записи считается тоже по ним (`OPTimeQuery`): часовой пояс не важен.

**Движение.** `WorkState` показывает тревогу, только пока она активна, а движение у двери длится несколько секунд — скрейп раз в 30 с почти всегда попадает мимо (за неделю до подписки `dvr_channel_motion` ни разу не был 1 при 17 записях `[M]` в архиве). Поэтому экспортер держит вторую сессию, подписанную на тревоги (DVRIP 1500 → регистратор присылает 1504 `AlarmInfo` на каждый старт и стоп, так уведомления получает XMeye), и запоминает срабатывания между скрейпами. Старт меньше чем через 60 с после стопа продолжает текущий эпизод, а не открывает новый. Камера Door сообщает не `VideoMotion`, а свою детекцию человека — `appEventHumanDetectAlarm` (Start/Stop через ~2 с); движением считаются оба события.

Алерт `CameraMotion` — для камер из `alert_dvr_motion_cameras` (регулярка по `title`, по умолчанию пусто — алерта нет). Это событие, а не авария: каждый эпизод — отдельное сообщение в Telegram (свой route в Alertmanager: `group_wait: 0s`, без `RESOLVED`), с временем начала по часам регистратора. Задержка — до ~45 с (скрейп 30 с + вычисление правил 15 с):

```hcl
alert_thresholds = {
  alert_dvr_motion_cameras = "Door"
}
```

**Медленные запросы — в фоне.** `StorageInfo` и список файлов архива заставляют регистратор лезть на диск. Пока поток с камеры рвётся и переподключается, он отвечает на них десятки секунд или не отвечает совсем (`StorageInfo` — от 24 до 90+ с), хотя статус каналов отдаёт за миллисекунды. Поэтому их опрашивает третья сессия раз в 2 мин (`--storage-interval`, таймаут 60 с), а скрейп берёт последний результат и спрашивает только статус: `SystemInfo`, `WorkState`, `NetWork.ChnStatus`, `ChannelTitle`. На весь скрейп отведено 8 с, включая ожидание сессии, которую держит предыдущий зависший запрос: экспортер отвечает раньше, чем Prometheus бросает скрейп (10 с). Таймаут не повторяется сразу новым логином: регистратор не пропал, а завис, и каждый лишний логин — ещё одна сессия, которую он закроет, когда отвиснет (за вечер с инцидентом их набралось 760). Подписка на тревоги после неудач переподключается с растущей паузой: 5 → 10 → … → 60 с.

**Разрывы записи.** Непрерывную запись регистратор режет на файлы фиксированной длины (`PacketLength`, у Door — 5 мин, у North — час), ровно на целых минутах, и каждый следующий файл начинается там, где кончился предыдущий. Файл, закончившийся не на целой минуте (±2 с), или дыра перед следующим файлом — это разрыв: поток с камеры оборвался и переподключился, регистратор перезагрузился (автообслуживание каждый день в ~05:03) или перевёл часы. `dvr_channel_record_breaks` — сколько таких разрывов было за последний час по часам регистратора. В обычный день — 0, в редкий час 1–2. 2 декабря 2026 у Door (камера на Wi-Fi 2.4 ГГц) с 18:35 было 7–9 разрывов в час, и каждый подвешивал DVRIP у всего регистратора на десятки секунд. За один запрос регистратор отдаёт не больше 64 файлов: если их больше, самые свежие не попадут в ответ и счётчик покажет меньше реального, но всё равно намного выше порога.

Алерты: `CameraOffline` (нет потока 5 мин), `CameraNotRecording` (камера в сети, но канал не пишется 10 мин), `CameraStreamUnstable` (больше `alert_dvr_record_breaks`, 3, разрывов записи за час во всех скрейпах за 10 мин — `min_over_time`, а не `for`: неудачные скрейпы во время тех же разрывов сбрасывали бы `for`; поток с камеры рвётся слишком коротко для `CameraOffline`; в описании — сколько видео потеряно; камеры из `alert_dvr_unstable_ignore`, регулярка по `title`, в него не попадают), `DvrRecordingStalled` (свежее видео старше `alert_dvr_record_age`, 600 с, — регистратор молча перестал писать), `DvrDiskProblem` (раздел не в норме или диска нет), `DvrArchiveShort` (архив короче `alert_dvr_archive_days`, 7 дней; после замены диска неделю это ожидаемо), `DvrAlarmFeedDown` (подписка на тревоги не держится 10 мин). Недоступный регистратор — общий `InstanceDown`. Одиночный пропуск скрейпа около 05:03 — ежедневная автоперезагрузка регистратора.

Если фоновый опрос диска застрял, метрики диска остаются от последнего удачного опроса (видно по `dvr_storage_poll_timestamp_seconds`), а `DvrRecordingStalled` не срабатывает ложно: застревание видно по таймаутам сессии `storage` (`dvr_request_timeouts_total`, панель на дашборде). Отдельного алерта на зависания DVRIP нет: их почти всегда вызывает переподключение камеры, а долгие зависания и так дают `InstanceDown`.

Пароль хранится только в `terraform.tfvars`. Прошивки XiongMai известны уязвимостями, в том числе в самом DVRIP, — регистратор и камеры не пробрасывать наружу (проверить UPnP на роутере), смотреть их только из LAN.

### 🌡️ Температура

Отдельный экспортер не нужен: коллектор `hwmon` включён в `node_exporter` по умолчанию и читает `/sys/class/hwmon`, то есть всё, для чего в ядре загружен драйвер. Обе ноды — ноутбуки Dell (`pve` — XPS 15 9560, `pve-2` — XPS 13 9365), набор чипов у них одинаковый:

| Чип                       | Что это                                       |
| ------------------------- | --------------------------------------------- |
| `platform_coretemp_0`     | Intel CPU: `temp1` — пакет, дальше ядра        |
| `nvme_nvme0`              | NVMe-накопитель                                |
| `platform_dell_smm_hwmon` | датчики и **вентиляторы** платы Dell           |
| `thermal_thermal_zone*`   | ACPI-зоны и чипсет (`pch_skylake`)             |

Метрики: `node_hwmon_temp_celsius{chip,sensor}`, обороты — `node_hwmon_fan_rpm`. Человекочитаемое имя сенсора лежит отдельно, в `node_hwmon_sensor_label` (у `coretemp` `temp1` → `Package id 0`).

Быстрая проверка, что железо вообще отдаёт температуру, — до установки экспортера:

```bash
ssh root@192.168.1.10 'for d in /sys/class/hwmon/hwmon*; do echo "$d: $(cat $d/name)"; done'
```

Пусто или только `acpitz` — значит драйвер не загружен: поставьте `lm-sensors`, прогоните `sensors-detect` и допишите нужные модули (`nct6775`, `it87`, `drivetemp` для SATA-дисков) в `/etc/modules`. Ни на `pve`, ни на `pve-2` этого не потребовалось — `coretemp`, `nvme` и `dell_smm` подхватываются сами.

`pve-2` скрейпится **через IPSec-туннель** (`192.168.2.10:9100`, RTT ~3 мс) — наружу порт экспортера открывать не надо, туннель уже несёт LAN второй площадки.

**Дашборд:** «Homelab — температура» (`ansible/roles/monitoring/files/dashboards/homelab-temperature.json`) — только физические устройства: максимум по хостам, CPU, диски, все сенсоры, вентиляторы; фильтры по хосту и чипу. У роутеров Keenetic `hwmon` нет — их SoC берётся из `thermal_zone` (в плитке максимума и на графике CPU). Список хостов — те, кто отдаёт температуру прямо сейчас (`query_result`, а не `label_values`, который ещё пару часов помнит пропавшие серии), поэтому новое железо появляется само, а убранное — сразу исчезает. Температура есть и в Node Exporter Full — свёрнутая строка *Hardware Misc*.

**LXC-контейнеры температуру не отдают.** Контейнер видит `/sys/class/hwmon` и thermal zones своей ноды, и без этого каждый LXC показывал бы температуру ноды как свою, а `HighTemperature` срабатывал бы по разу на контейнер. Роль `node_exporter` по фактам Ansible (`virtualization_type: lxc`, `virtualization_role: guest`) добавляет внутри контейнера `--no-collector.hwmon --no-collector.thermal_zone` (список — `node_exporter_container_args`). VM датчиков не видят и так.

**Алерт:** `HighTemperature` — выше `alert_temp_threshold` (85 °C) дольше `alert_temp_for` (5 мин). Правило смотрит только на чипы из `alert_temp_chips` (CPU и диски): ACPI-зоны, батарея и часть датчиков платы на многих машинах врут (у `dell_smm` один сенсор стабильно показывает 0 °C), поэтому в правило они не входят — на дашборде видны все. Устройства без `hwmon` (роутеры) попадают в правило по SoC из `thermal_zone`; `type`/`zone` переименовываются в `chip`/`sensor`, так что текст алерта тот же.

### 📊 Дашборды

Grafana получает Prometheus-датасорс и папку `Homelab` через provisioning — руками ничего подключать не надо.

**Homelab — обзор** (`files/dashboards/homelab-overview.json`) — домашняя страница Grafana, вся инфраструктура на одном экране:

| Блок | Что показывает |
| --- | --- |
| Плитки | площадки в сети / недоступны, сколько хостов отвечает и сколько нет, остановленные гости с автозапуском, упавшие blackbox-пробы, критичные алерты и предупреждения |
| Активные алерты | что сейчас в firing, с хостом и точкой монтирования |
| Хосты | всё с node_exporter: статус, uptime, CPU, RAM, самый заполненный диск, t° CPU/SoC (только у гипервизоров и роутеров — LXC видят датчики хоста); клик по имени — Node Exporter Full по этому хосту |
| Гости Proxmox | все VM/CT обеих нод из pve_exporter: статус, автозапуск, CPU, RAM, uptime; клик — дашборд Proxmox ноды |
| Хранилища Proxmox | заполненность пулов, включая thin-pool `local-lvm` |
| WAN | входящий и исходящий трафик роутеров — двумя графиками, без второй оси |

Фильтр `Площадка` (метка `site` из `monitoring_targets`) сужает всё сразу. Новый хост с метками `site`/`role` появляется на дашборде сам. Зелёный/оранжевый/красный — только статусы, и всегда рядом с текстом или числом; у роутеров на графиках закреплённые цвета, поэтому фильтр их не перекрашивает. Домашнюю страницу задаёт `grafana_home_dashboard` в роли.

**Homelab — коммутаторы** (`files/dashboards/homelab-switches.json`) — оба коммутатора на одном экране: статус, uptime, CPU/RAM, температура; история линка по каждому порту; трафик SNMP-портов (bit/s) и пакеты SKS3200; договорённые скорости линков; члены LAG (selected / standby; агрегат задуман как резервирование, standby — норма); порты с ошибками за выбранный период. Фильтр `Коммутатор` сужает всё сразу. На обзорной странице недоступный коммутатор считается в плитке «Не отвечают».

**Homelab — видеонаблюдение** (`files/dashboards/homelab-dvr.json`) — регистратор и камеры: связь с регистратором, возраст последней записи, глубина архива, состояние и ёмкость диска; плитки «в сети» и «пишется» по каждой камере; история связи с камерами и детектора движения, битрейт, глубина архива во времени. Фильтр `Регистратор`. Недоступный регистратор тоже считается в плитке «Не отвечают» на обзоре.

**k3s — обзор** (`files/dashboards/k3s-overview.json`) — кластер k3s на одном экране. Метрики Kubernetes собирает Prometheus из kube-prometheus-stack внутри кластера, но хранит их всего несколько дней. Поэтому основной Prometheus забирает нужные дашборду серии через federation (`monitoring_federation` в `terraform.tfvars`, job `k3s-federate`) и держит их 30 дней, как всё остальное. Все такие серии получают метку `cluster="k3s"`. Метрики нод (CPU, RAM, диск, uptime) берутся из собственного node_exporter на нодах (job `node`, `role="k3s"`). Сам Prometheus кластера опубликован на NodePort:

```bash
helm upgrade kps prometheus-community/kube-prometheus-stack -n monitoring --reuse-values \
  --set prometheus.service.type=NodePort --set prometheus.service.nodePort=30090
```

| Блок | Что показывает |
| --- | --- |
| Плитки | ноды Ready / не Ready, поды Running, проблемные поды, рестарты за период, workloads без нужного числа реплик, критичные алерты и предупреждения |
| Ресурсы кластера | CPU и RAM — фактическая загрузка и доля, зарезервированная requests; корневой диск (он же ёмкость Longhorn) |
| Активные алерты | firing-алерты kube-prometheus-stack (без Watchdog/InfoInhibitor) |
| Ноды | роль, Ready, CPU / CPU req, RAM / RAM req, диск `/`, число подов, uptime |
| Проблемные поды, workloads не в норме | что именно сломано: под с причиной (Pending, CrashLoopBackOff…) и нодой; Deployment/StatefulSet/DaemonSet с готово/нужно |
| CPU и RAM по нодам | графики по трём нодам, у каждой свой закреплённый цвет |
| CPU и RAM по namespace | кто сколько потребляет сейчас, по убыванию |
| Рестарты подов, PVC | поды с перезапусками за период и причиной последнего завершения; заполненность томов |
| API server | p99 задержки чтения/записи и доля ответов 5xx |

Фильтр `Namespace` сужает поды, workloads, namespace-панели и PVC; ноды и алерты показываются всегда.

**Что федерируется.** Список `match[]` лежит в роли (`monitoring_federation_match`): всё от kube-state-metrics, статистика PVC и `kubelet_running_pods`, `apiserver_request_total` и recording rules kube-prometheus-stack (requests по namespace и подам, CPU и память контейнеров, квантили задержки API). Это около 11 тысяч серий. Сырые гистограммы apiserver/etcd и cadvisor (около 200 тысяч серий) остаются в кластере: дашборду хватает recording rules. Новой панели нужна другая метрика — добавить её селектор в `monitoring_federation_match`.

Плитки «Критичные»/«Предупр.» и таблица «Активные алерты» читают Prometheus кластера напрямую (датасорс `k3s`, `grafana_extra_datasources`): `ALERTS` не федерируется, иначе алерты кластера попали бы в счётчики Homelab overview. Federation сам под присмотром: если Prometheus кластера недоступен, `up{job="k3s-federate"} == 0` поднимает общий алерт `InstanceDown`.

**Добавить дашборд с grafana.com** (способ «как надо», остаётся в IaC). На странице дашборда — например <https://grafana.com/grafana/dashboards/1860> — берётся его ID и номер ревизии, и добавляется в `grafana_dashboards` в `terraform.tfvars`:

```hcl
grafana_dashboards = [
  { name = "node-exporter-full",  gnet_id = 1860, revision = 37 },
  { name = "prometheus-overview", gnet_id = 3662, revision = 2 },
  { name = "alertmanager",        gnet_id = 9578, revision = 4 },
]
```

`tofu apply` — JSON скачивается в `/var/lib/grafana/dashboards/<name>.json`, плейсхолдер датасорса в нём подменяется на провиженный Prometheus, Grafana перезапускается и дашборд появляется в папке `Homelab`. Удалили строку → `apply` → дашборд убирается из списка (сам файл при этом остаётся на диске, если он больше не нужен — снести вручную).

**Свой дашборд в репозитории.** JSON, положенный в `ansible/roles/monitoring/files/dashboards/`, раскатывается сам — так живёт температурный дашборд. Датасорс в файле пишется плейсхолдером `${DS_PROMETHEUS}`, роль подменяет его на провиженный Prometheus при копировании. Собрать такой можно в UI: `Export → Save to file`, затем положить файл в эту папку и сделать `tofu apply`.

**Свой дашборд в UI.** Собрать в UI → `Share → Export → Save to file` → положить JSON рядом и раскатывать копированием, либо (проще) оставить его жить в UI: у провижининга стоит `allowUiUpdates: true`, так что править провиженные дашборды и создавать новые через интерфейс можно. Но созданное в UI живёт только в базе Grafana на ВМ и пропадёт при пересоздании ВМ — в отличие от того, что описано в `grafana_dashboards`.

> Ревизия пришпилена намеренно: обновление дашборда автором не поменяет ваш борд молча. Хотите новее — поднимите `revision` (у Node Exporter Full актуальная — 45).

### Запуск

```bash
cd envs/pve-monitoring
cp terraform.tfvars.example terraform.tfvars   # токен API, пароль Grafana, список устройств
tofu init
tofu plan
tofu apply
```

### Заметки

- **Зарезервировать MAC на роутере** (как для k3s) — иначе ВМ попадает в ограниченный профиль без WAN и установка падает на скачивании.
- `192.168.1.40` должен быть свободен и вне DHCP-пула.
- Cloud-image (`noble-server-cloudimg-amd64.img`) уже качает `envs/pve-k3s`, поэтому здесь стоит `download_image = false` — окружение просто использует готовый файл. Если разворачивать мониторинг на ноде без k3s, поставить `true`.
- `qemu_agent_enabled` — та же логика, что у k3s: на первом apply `false`, потом `true` + перезагрузка ВМ.
- `memory_floating_mb` — нижняя граница ballooning: пока нода занята больше ~80%, Proxmox ужимает ВМ до этого значения и отдаёт освободившееся другим гостям; `0` — без balloon-устройства, ВМ всегда держит `memory_mb`. Как и агент, применяется только после перезапуска ВМ со стороны Proxmox (`qm reboot 210`); `reboot` изнутри гостя не хватит.
- **Grafana Labs отдаёт 403 на российские IP** (`apt.grafana.com`, `dl.grafana.com`). Если ВМ ходит в интернет напрямую, задача `Fetch the Grafana apt signing key` падает с `HTTP Error 403: Access Denied` — ВМ нужен другой путь до этих хостов — прокси или зеркало (весь остальной стек ставится с GitHub и не затронут).
- Версии компонентов пришпилены переменными модуля (`prometheus_version`, `alertmanager_version`, `node_exporter_version`, `grafana_version`). Бинарь переустанавливается, только если версия на диске реально отличается.
- Ретеншн метрик — `prometheus_retention_time` (по умолчанию 30 дней); увеличивая его, увеличивайте и `disk_size`.
- Правки в роли `monitoring` → повторный `tofu apply` перезапускает Ansible **без** пересоздания ВМ.
