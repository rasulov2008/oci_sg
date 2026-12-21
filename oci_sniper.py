#!/usr/bin/env python3
"""
OCI Always Free Instance Sniper (Singapore / ap-singapore-1)
------------------------------------------------------------
Приоритет:
  1. Сначала пытается создать VM.Standard.A1.Flex (ARM Ampere, 2 OCPU / 12 GB RAM —
     актуальный лимит Always Free с июня 2026; для PAYG можно выставить 4 / 24).
  2. Если на ARM нет свободных мощностей ("Out of host capacity"), пробует
     создать VM.Standard.E2.1.Micro (AMD x86, 1/8 OCPU / 1 GB RAM).

Особенности:
  - Автоматически находит Availability Domain, публичную подсеть (или создаёт VCN
    с выходом в интернет, если сети ещё нет) и свежий образ Ubuntu.
  - Проверяет уже существующие инстансы, чтобы не создавать дубликаты.
  - Опционально отправляет уведомление в Telegram с публичным IP созданного сервера.
"""

import json
import os
import stat
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from typing import Optional

import oci


# =============================================================================
# Настройки (можно переопределять через переменные окружения в GitHub Actions)
# =============================================================================
REGION = os.getenv("OCI_REGION", "ap-singapore-1").strip()

# Актуальный Always Free лимит с июня 2026: 2 OCPU и 12 GB RAM.
# Если аккаунт переведён на Pay-As-You-Go (PAYG), можно задать 4 и 24.
ARM_OCPUS = float(os.getenv("ARM_OCPUS", "2"))
ARM_MEMORY_GB = float(os.getenv("ARM_MEMORY_GB", "12"))
ARM_DISPLAY_NAME = os.getenv("ARM_DISPLAY_NAME", "free-arm-sg")
MICRO_DISPLAY_NAME = os.getenv("MICRO_DISPLAY_NAME", "free-micro-sg")
BOOT_VOLUME_GB = int(os.getenv("BOOT_VOLUME_GB", "50"))

# Если "true", скрипт остановится сразу после создания Micro и не будет
# продолжать охотиться за ARM в следующих запусках.
# По умолчанию "false": создаст Micro как запасной, но продолжит ловить ARM.
STOP_AFTER_MICRO = os.getenv("STOP_AFTER_MICRO", "false").lower() == "true"

# Параметры цикла внутри одного запуска (удобно для GitHub Actions cron)
MAX_RUN_SECONDS = int(os.getenv("MAX_RUN_SECONDS", "270"))  # ~4.5 минуты
RETRY_INTERVAL = int(os.getenv("RETRY_INTERVAL", "55"))     # пауза между попытками (сек)

ACTIVE_STATES = {"PROVISIONING", "RUNNING", "STARTING", "STOPPING", "STOPPED"}


def log(msg: str) -> None:
    ts = time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime())
    print(f"[{ts}] {msg}", flush=True)


def send_telegram(text: str) -> None:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        return
    try:
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        payload = urllib.parse.urlencode({
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
        }).encode("utf-8")
        req = urllib.request.Request(url, data=payload, method="POST")
        with urllib.request.urlopen(req, timeout=15) as resp:
            if resp.status != 200:
                log(f"Telegram ответил статусом {resp.status}")
    except Exception as exc:
        log(f"Не удалось отправить сообщение в Telegram: {exc}")


def build_oci_config() -> tuple[dict, str]:
    required = ["OCI_USER", "OCI_TENANCY", "OCI_FINGERPRINT", "OCI_PRIVATE_KEY", "OCI_SSH_PUBLIC_KEY"]
    missing = [k for k in required if not os.getenv(k, "").strip()]
    if missing:
        raise RuntimeError(f"Не заданы обязательные секреты/переменные: {', '.join(missing)}")

    # Сохраняем приватный ключ во временный файл с правами 600
    private_key = os.environ["OCI_PRIVATE_KEY"].strip() + "\n"
    fd, key_path = tempfile.mkstemp(prefix="oci_key_", suffix=".pem")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(private_key)
    os.chmod(key_path, stat.S_IRUSR | stat.S_IWUSR)

    config = {
        "user": os.environ["OCI_USER"].strip(),
        "tenancy": os.environ["OCI_TENANCY"].strip(),
        "fingerprint": os.environ["OCI_FINGERPRINT"].strip(),
        "region": REGION,
        "key_file": key_path,
    }
    oci.config.validate_config(config)
    return config, key_path


def get_or_create_public_subnet(vn_client: oci.core.VirtualNetworkClient, compartment_id: str) -> str:
    # 1. Ищем существующую публичную подсеть
    subnets = vn_client.list_subnets(compartment_id=compartment_id).data
    for subnet in subnets:
        if subnet.lifecycle_state == "AVAILABLE" and not subnet.prohibit_public_ip_on_vnic:
            log(f"Найдена публичная подсеть: {subnet.display_name} ({subnet.id})")
            return subnet.id

    # 2. Если публичной подсети нет — создаём VCN + Internet Gateway + Route Table + Subnet
    log("Публичная подсеть не найдена. Создаю VCN с выходом в интернет...")
    vcn = vn_client.create_vcn(
        oci.core.models.CreateVcnDetails(
            cidr_block="10.0.0.0/16",
            compartment_id=compartment_id,
            display_name="free-tier-vcn",
            dns_label="freetiervcn",
        )
    ).data
    oci.wait_until(vn_client, vn_client.get_vcn(vcn.id), "lifecycle_state", "AVAILABLE")

    igw = vn_client.create_internet_gateway(
        oci.core.models.CreateInternetGatewayDetails(
            compartment_id=compartment_id,
            vcn_id=vcn.id,
            is_enabled=True,
            display_name="free-tier-igw",
        )
    ).data
    oci.wait_until(vn_client, vn_client.get_internet_gateway(igw.id), "lifecycle_state", "AVAILABLE")

    vn_client.update_route_table(
        vcn.default_route_table_id,
        oci.core.models.UpdateRouteTableDetails(
            route_rules=[
                oci.core.models.RouteRule(
                    destination="0.0.0.0/0",
                    destination_type="CIDR_BLOCK",
                    network_entity_id=igw.id,
                )
            ]
        ),
    )

    subnet = vn_client.create_subnet(
        oci.core.models.CreateSubnetDetails(
            cidr_block="10.0.0.0/24",
            compartment_id=compartment_id,
            vcn_id=vcn.id,
            display_name="free-tier-public-subnet",
            dns_label="publicsub",
            prohibit_public_ip_on_vnic=False,
        )
    ).data
    oci.wait_until(vn_client, vn_client.get_subnet(subnet.id), "lifecycle_state", "AVAILABLE")
    log(f"Создана публичная подсеть: {subnet.display_name} ({subnet.id})")
    return subnet.id


def find_ubuntu_image(compute_client: oci.core.ComputeClient, compartment_id: str, shape: str) -> str:
    images = compute_client.list_images(
        compartment_id=compartment_id,
        operating_system="Canonical Ubuntu",
        shape=shape,
        sort_by="TIMECREATED",
        sort_order="DESC",
    ).data
    if not images:
        raise RuntimeError(f"Не найден образ Ubuntu для формы {shape}")

    # Предпочитаем стандартную Ubuntu (не Minimal), свежую LTS
    for img in images:
        name = img.display_name or ""
        if "Minimal" not in name and ("24.04" in name or "22.04" in name):
            log(f"Образ для {shape}: {name}")
            return img.id

    log(f"Образ для {shape}: {images[0].display_name}")
    return images[0].id


def get_existing_shapes(compute_client: oci.core.ComputeClient, compartment_id: str) -> set[str]:
    instances = compute_client.list_instances(compartment_id=compartment_id).data
    active = {inst.shape for inst in instances if inst.lifecycle_state in ACTIVE_STATES}
    return active


def fetch_public_ip(
    compute_client: oci.core.ComputeClient,
    vn_client: oci.core.VirtualNetworkClient,
    compartment_id: str,
    instance_id: str,
) -> Optional[str]:
    for _ in range(6):
        time.sleep(5)
        try:
            attachments = compute_client.list_vnic_attachments(
                compartment_id=compartment_id,
                instance_id=instance_id,
            ).data
            if attachments and attachments[0].vnic_id:
                vnic = vn_client.get_vnic(attachments[0].vnic_id).data
                if vnic.public_ip:
                    return vnic.public_ip
        except Exception:
            pass
    return None


def try_launch(
    compute_client: oci.core.ComputeClient,
    vn_client: oci.core.VirtualNetworkClient,
    compartment_id: str,
    ad_name: str,
    subnet_id: str,
    ssh_public_key: str,
    shape: str,
    image_id: str,
    display_name: str,
    ocpus: Optional[float] = None,
    memory_gb: Optional[float] = None,
) -> str:
    """
    Пытается создать инстанс. Возвращает статус:
      - "CREATED"      — успешно создан
      - "OUT_OF_CAP"   — нет свободных мощностей
      - "RATE_LIMITED" — 429 TooManyRequests
      - "LIMIT"        — превышен лимит аккаунта (400 LimitExceeded)
    """
    kwargs = dict(
        availability_domain=ad_name,
        compartment_id=compartment_id,
        display_name=display_name,
        shape=shape,
        create_vnic_details=oci.core.models.CreateVnicDetails(
            subnet_id=subnet_id,
            assign_public_ip=True,
        ),
        source_details=oci.core.models.InstanceSourceViaImageDetails(
            source_type="image",
            image_id=image_id,
            boot_volume_size_in_gbs=BOOT_VOLUME_GB,
        ),
        metadata={"ssh_authorized_keys": ssh_public_key},
    )
    if shape == "VM.Standard.A1.Flex" and ocpus and memory_gb:
        kwargs["shape_config"] = oci.core.models.LaunchInstanceShapeConfigDetails(
            ocpus=ocpus,
            memory_in_gbs=memory_gb,
        )

    try:
        log(f"Запрашиваю {shape} ({display_name}) в {ad_name}...")
        resp = compute_client.launch_instance(oci.core.models.LaunchInstanceDetails(**kwargs))
        instance = resp.data
        ip = fetch_public_ip(compute_client, vn_client, compartment_id, instance.id)
        msg = (
            f"УСПЕХ! Создан сервер {shape} ({display_name}) в {REGION}.\n"
            f"Public IP: {ip or 'проверьте в OCI Console'}\n"
            f"SSH: ssh ubuntu@{ip or '<IP>'}"
        )
        log(msg)
        send_telegram(f"🎉 <b>Oracle Cloud ({REGION})</b>\n{msg}")
        return "CREATED"

    except oci.exceptions.ServiceError as err:
        text = f"{err.code or ''} {err.message or ''}"
        if err.status == 500 and ("capacity" in text.lower() or "InternalError" in text):
            log(f"[{shape}] Нет свободных мощностей (Out of host capacity).")
            return "OUT_OF_CAP"
        if err.status == 429:
            log(f"[{shape}] Слишком частые запросы (429 TooManyRequests).")
            return "RATE_LIMITED"
        if err.status == 400 and "LimitExceeded" in text:
            log(f"[{shape}] Достигнут лимит аккаунта: {err.message}")
            return "LIMIT"
        if err.status == 401:
            log(f"ОШИБКА АВТОРИЗАЦИИ (401): проверьте OCI_USER, OCI_TENANCY, OCI_FINGERPRINT и OCI_PRIVATE_KEY.")
            raise
        log(f"[{shape}] Неожиданная ошибка API ({err.status} {err.code}): {err.message}")
        return "OUT_OF_CAP"


def main() -> int:
    key_path = None
    try:
        config, key_path = build_oci_config()
        compartment_id = os.getenv("OCI_COMPARTMENT_ID", "").strip() or config["tenancy"]
        ssh_public_key = os.environ["OCI_SSH_PUBLIC_KEY"].strip()

        identity_client = oci.identity.IdentityClient(config)
        compute_client = oci.core.ComputeClient(config)
        vn_client = oci.core.VirtualNetworkClient(config)

        # Проверяем, что уже создано
        existing = get_existing_shapes(compute_client, compartment_id)
        has_arm = "VM.Standard.A1.Flex" in existing
        has_micro = "VM.Standard.E2.1.Micro" in existing

        log(f"Регион: {REGION} | Уже есть ARM: {has_arm} | Уже есть Micro: {has_micro}")

        if has_arm:
            log("ARM-сервер (VM.Standard.A1.Flex) уже создан! Новые запросы не требуются.")
            return 0
        if has_micro and STOP_AFTER_MICRO:
            log("Micro-сервер уже создан и STOP_AFTER_MICRO=true. Завершаю работу.")
            return 0

        ads = identity_client.list_availability_domains(compartment_id).data
        if not ads:
            raise RuntimeError("Не найдено ни одного Availability Domain.")
        ad_name = ads[0].name
        log(f"Availability Domain: {ad_name}")

        subnet_id = os.getenv("OCI_SUBNET_ID", "").strip() or get_or_create_public_subnet(vn_client, compartment_id)

        arm_image_id = find_ubuntu_image(compute_client, compartment_id, "VM.Standard.A1.Flex")
        micro_image_id = None if has_micro else find_ubuntu_image(compute_client, compartment_id, "VM.Standard.E2.1.Micro")

        deadline = time.monotonic() + MAX_RUN_SECONDS
        arm_limit_hit = False
        micro_limit_hit = has_micro
        attempt = 0

        while True:
            attempt += 1
            log(f"--- Попытка #{attempt} ---")
            rate_limited = False

            # ПРИОРИТЕТ 1: Самая мощная бесплатная машина — ARM Ampere A1.Flex
            if not arm_limit_hit:
                res = try_launch(
                    compute_client=compute_client,
                    vn_client=vn_client,
                    compartment_id=compartment_id,
                    ad_name=ad_name,
                    subnet_id=subnet_id,
                    ssh_public_key=ssh_public_key,
                    shape="VM.Standard.A1.Flex",
                    image_id=arm_image_id,
                    display_name=ARM_DISPLAY_NAME,
                    ocpus=ARM_OCPUS,
                    memory_gb=ARM_MEMORY_GB,
                )
                if res == "CREATED":
                    return 0
                if res == "LIMIT":
                    arm_limit_hit = True
                if res == "RATE_LIMITED":
                    rate_limited = True

            # ПРИОРИТЕТ 2: Запасной вариант — AMD Micro (VM.Standard.E2.1.Micro)
            if not micro_limit_hit and micro_image_id:
                res = try_launch(
                    compute_client=compute_client,
                    vn_client=vn_client,
                    compartment_id=compartment_id,
                    ad_name=ad_name,
                    subnet_id=subnet_id,
                    ssh_public_key=ssh_public_key,
                    shape="VM.Standard.E2.1.Micro",
                    image_id=micro_image_id,
                    display_name=MICRO_DISPLAY_NAME,
                )
                if res == "CREATED":
                    micro_limit_hit = True
                    if STOP_AFTER_MICRO:
                        return 0
                elif res == "LIMIT":
                    micro_limit_hit = True
                elif res == "RATE_LIMITED":
                    rate_limited = True

            if arm_limit_hit and micro_limit_hit:
                log("По обоим типам машин достигнут лимит аккаунта. Останавливаюсь.")
                return 0

            remaining = deadline - time.monotonic()
            sleep_for = 90 if rate_limited else RETRY_INTERVAL
            if remaining <= sleep_for:
                log("Время текущего запуска истекло. Следующая серия попыток запустится по расписанию.")
                return 0

            log(f"Жду {sleep_for} сек до следующей попытки...")
            time.sleep(sleep_for)

    finally:
        if key_path and os.path.exists(key_path):
            try:
                os.remove(key_path)
            except OSError:
                pass


if __name__ == "__main__":
    sys.exit(main())
