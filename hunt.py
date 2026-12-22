"""Ловец Always Free VM в Oracle Cloud: сначала A1.Flex (2/12), потом E2.1.Micro."""
import json, os, random, sys, time, urllib.request
import oci

A1, MICRO = "VM.Standard.A1.Flex", "VM.Standard.E2.1.Micro"
NAMES = {A1: "free-a1", MICRO: "free-micro"}

INTERVAL = 75                # пауза между циклами, сек
GAP = 20                     # пауза между A1 и Micro
MAX_BACKOFF = 900            # потолок после 429
RUNTIME = 330 * 60           # время одного запуска (лимит job 6 часов)
STATUS_EVERY = 3600          # статус в Telegram

env = os.environ
TENANCY = env["OCI_TENANCY"].strip()


def tg(text):
    try:
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{env['TG_TOKEN'].strip()}/sendMessage",
            data=json.dumps({"chat_id": env["TG_CHAT_ID"].strip(), "text": text[:4000]}).encode(),
            headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=15)
    except Exception as e:
        print("Telegram error:", type(e).__name__)


def stop_workflow():
    with open(env.get("GITHUB_OUTPUT", os.devnull), "a") as f:
        f.write("stop=true\n")


config = {
    "user": env["OCI_USER"].strip(),
    "tenancy": TENANCY,
    "fingerprint": env["OCI_FINGERPRINT"].strip(),
    "key_content": env["OCI_KEY"],
    "region": env.get("OCI_REGION", "ap-singapore-1"),
}
oci.config.validate_config(config)
opts = dict(retry_strategy=oci.retry.NoneRetryStrategy(), timeout=(10, 60))
compute = oci.core.ComputeClient(config, **opts)
network = oci.core.VirtualNetworkClient(config, **opts)
identity = oci.identity.IdentityClient(config, **opts)


def find_subnet():
    if env.get("OCI_SUBNET", "").strip():
        return env["OCI_SUBNET"].strip()
    for s in network.list_subnets(TENANCY).data:
        if s.lifecycle_state == "AVAILABLE" and not s.prohibit_public_ip_on_vnic:
            return s.id
    raise RuntimeError("Нет публичной подсети. Создай VCN: Networking → VCN Wizard")


def find_image(shape):
    images = compute.list_images(
        TENANCY, operating_system="Canonical Ubuntu", operating_system_version="24.04",
        shape=shape, sort_by="TIMECREATED", sort_order="DESC").data
    for i in images:
        if "Minimal" not in i.display_name:
            return i.id
    raise RuntimeError(f"Не найден образ Ubuntu 24.04 для {shape}")


def existing():
    data = oci.pagination.list_call_get_all_results(compute.list_instances, TENANCY).data
    return {i.shape: i for i in data if i.lifecycle_state not in ("TERMINATED", "TERMINATING")}


def public_ip(instance_id):
    for _ in range(30):
        time.sleep(10)
        try:
            for a in compute.list_vnic_attachments(TENANCY, instance_id=instance_id).data:
                if a.vnic_id:
                    ip = network.get_vnic(a.vnic_id).data.public_ip
                    if ip:
                        return ip
        except Exception:
            pass
    return "не получен, посмотри в консоли"


def launch(shape, ad, subnet, image):
    m = oci.core.models
    details = dict(
        compartment_id=TENANCY, availability_domain=ad, shape=shape,
        display_name=NAMES[shape],
        source_details=m.InstanceSourceViaImageDetails(image_id=image, boot_volume_size_in_gbs=50),
        create_vnic_details=m.CreateVnicDetails(subnet_id=subnet, assign_public_ip=True),
        metadata={"ssh_authorized_keys": env["SSH_PUBLIC_KEY"].strip()})
    if shape == A1:
        details["shape_config"] = m.LaunchInstanceShapeConfigDetails(ocpus=2, memory_in_gbs=12)
    return compute.launch_instance(m.LaunchInstanceDetails(**details)).data


def main():
    subnet = find_subnet()
    ads = [a.name for a in identity.list_availability_domains(TENANCY).data]
    images = {s: find_image(s) for s in (A1, MICRO)}
    disabled, attempts, limited, last = set(), 0, 0, "-"
    start = last_status = time.time()
    delay = INTERVAL

    while time.time() - start < RUNTIME:
        try:
            have = existing()
            if A1 in have:
                tg("✅ A1 уже есть в аккаунте. Охота закончена.")
                return stop_workflow()
            todo = [s for s in (A1, MICRO) if s not in have and s not in disabled]
            if not todo:
                tg("🏁 Пробовать больше нечего (лимит или ошибка). Останавливаюсь.")
                return stop_workflow()

            throttled = False
            for n, shape in enumerate(todo):
                if n:
                    time.sleep(GAP)
                ad = ads[attempts % len(ads)]
                attempts += 1
                try:
                    inst = launch(shape, ad, subnet, images[shape])
                    tg(f"🎉 Поймал {shape}! Жду IP...")
                    tg(f"🖥 {NAMES[shape]}\nssh ubuntu@{public_ip(inst.id)}")
                    print("SUCCESS", shape)
                    break  # на следующем цикле перепроверим, что есть
                except oci.exceptions.ServiceError as e:
                    msg = str(e.message)
                    last = f"{shape.split('.')[-1]}: {e.status} {e.code}"
                    print(attempts, last)
                    if e.status == 429:
                        throttled = True
                        break
                    if "capacity" in msg.lower() or e.status in (502, 503, 504) or e.status == 500:
                        continue
                    if e.status == 401:
                        raise
                    disabled.add(shape)  # лимит, квота, неверный параметр
                    tg(f"⚠️ {shape} отключён: {e.code}: {msg}")

            if throttled:
                limited += 1
                delay = min(delay * 2, MAX_BACKOFF)
            else:
                delay = INTERVAL
        except oci.exceptions.ServiceError as e:
            if e.status in (401, 403, 404):
                raise
            print("API", e.status, e.code)
            delay = min(delay * 2, MAX_BACKOFF)
        except (oci.exceptions.RequestException, oci.exceptions.ConnectTimeout) as e:
            print("network:", type(e).__name__)

        if time.time() - last_status >= STATUS_EVERY:
            tg(f"⏳ Ищу. Попыток: {attempts}, 429: {limited}, последнее: {last}")
            last_status = time.time()
        time.sleep(delay + random.uniform(0, 15))

    tg(f"🔁 Смена окончена. Попыток: {attempts}, 429: {limited}, последнее: {last}")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        info = f"{e.status} {e.code}: {e.message}" if isinstance(e, oci.exceptions.ServiceError) else f"{type(e).__name__}: {e}"
        tg("❌ Фатальная ошибка, охота остановлена. " + info)
        print("FATAL", type(e).__name__)
        stop_workflow()
        sys.exit(1)
