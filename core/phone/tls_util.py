"""手机 HTTPS 自签证书生成（含局域网 IP SAN，便于 PWA 安装）。"""

from __future__ import annotations

import datetime
import ipaddress
import os
import socket
from pathlib import Path

from core.utils.logger import logger


def _local_ipv4_addrs() -> list[str]:
    """收集本机非回环 IPv4，供证书 SAN 使用。"""
    found: set[str] = set()
    try:
        hostname = socket.gethostname()
        for info in socket.getaddrinfo(hostname, None, socket.AF_INET):
            ip = info[4][0]
            if not ip.startswith("127."):
                found.add(ip)
    except Exception:
        pass
    # UDP 探测默认出口网卡地址（不真正发包）
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 80))
            ip = s.getsockname()[0]
            if ip and not ip.startswith("127."):
                found.add(ip)
        finally:
            s.close()
    except Exception:
        pass
    # 常见内网枚举兜底
    try:
        for ip in socket.gethostbyname_ex(socket.gethostname())[2]:
            if not ip.startswith("127."):
                found.add(ip)
    except Exception:
        pass
    return sorted(found)


def _extra_hosts_from_env() -> list[str]:
    raw = os.environ.get("PHONE_TLS_HOSTS", "") or ""
    return [h.strip() for h in raw.split(",") if h.strip()]


def _build_san_entries() -> list:
    from cryptography import x509

    names: list = [
        x509.DNSName("localhost"),
        x509.IPAddress(ipaddress.IPv4Address("127.0.0.1")),
        x509.IPAddress(ipaddress.IPv6Address("::1")),
    ]
    seen = {"localhost", "127.0.0.1", "::1"}
    for ip in _local_ipv4_addrs():
        if ip in seen:
            continue
        try:
            names.append(x509.IPAddress(ipaddress.ip_address(ip)))
            seen.add(ip)
        except ValueError:
            continue
    for host in _extra_hosts_from_env():
        if host in seen:
            continue
        seen.add(host)
        try:
            addr = ipaddress.ip_address(host)
            names.append(x509.IPAddress(addr))
        except ValueError:
            names.append(x509.DNSName(host))
    return names


def _cert_covers_local(cert_path: Path) -> bool:
    """已有证书是否已覆盖当前局域网 IP（否则需重签）。"""
    try:
        from cryptography import x509
        from cryptography.hazmat.backends import default_backend

        data = cert_path.read_bytes()
        cert = x509.load_pem_x509_certificate(data, default_backend())
        # 旧证书是叶子证书（CA:FALSE），Android 无法安装为信任锚，必须重签
        try:
            bc = cert.extensions.get_extension_for_class(x509.BasicConstraints)
            if not bc.value.ca:
                logger.info("existing cert is not CA, regenerate", module="PhoneTLS")
                return False
        except x509.ExtensionNotFound:
            return False
        try:
            ext = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName)
            san = ext.value
        except x509.ExtensionNotFound:
            return False
        covered: set[str] = set()
        for name in san:
            if isinstance(name, x509.DNSName):
                covered.add(name.value)
            elif isinstance(name, x509.IPAddress):
                covered.add(str(name.value))
        needed = set(_local_ipv4_addrs())
        # 至少一个本机局域网 IP 在证书里即可
        if not needed:
            return True
        return bool(needed & covered)
    except Exception as exc:
        logger.debug(f"cert cover check failed: {exc}", module="PhoneTLS")
        return False


def ensure_self_signed_cert(cert_path: str, key_path: str) -> tuple[str, str]:
    """若证书/密钥不存在，或未覆盖局域网 IP，则生成自签证书。

    可用环境变量：
    - PHONE_TLS_HOSTS：额外 SAN（逗号分隔 IP 或域名），如 192.168.x.x,phone.local
    - PHONE_TLS_FORCE_REGEN=1：强制重签
    """
    cert_p = Path(cert_path)
    key_p = Path(key_path)
    force = os.environ.get("PHONE_TLS_FORCE_REGEN", "").strip() in ("1", "true", "yes")

    if (
        not force
        and cert_p.is_file()
        and key_p.is_file()
        and _cert_covers_local(cert_p)
    ):
        return str(cert_p), str(key_p)

    cert_p.parent.mkdir(parents=True, exist_ok=True)
    key_p.parent.mkdir(parents=True, exist_ok=True)

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = issuer = x509.Name(
        [
            x509.NameAttribute(NameOID.COUNTRY_NAME, "CN"),
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "xiaoai-phone-bridge"),
            x509.NameAttribute(NameOID.COMMON_NAME, "open-xiaoai-phone"),
        ]
    )
    san_list = _build_san_entries()
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(datetime.datetime.utcnow() - datetime.timedelta(days=1))
        .not_valid_after(datetime.datetime.utcnow() + datetime.timedelta(days=3650))
        .add_extension(
            x509.SubjectAlternativeName(san_list),
            critical=False,
        )
        .add_extension(
            # CA:TRUE：自签证书兼作 CA，Android/iOS 才能安装为信任锚；
            # 叶子证书（CA:FALSE）在手机上无法信任，浏览器地址栏永远红叉
            x509.BasicConstraints(ca=True, path_length=None),
            critical=True,
        )
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                key_encipherment=True,
                key_cert_sign=True,
                content_commitment=False,
                data_encipherment=False,
                key_agreement=False,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .sign(key, hashes.SHA256())
    )

    key_p.write_bytes(
        key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.TraditionalOpenSSL,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    cert_p.write_bytes(cert.public_bytes(serialization.Encoding.PEM))

    san_desc = []
    for n in san_list:
        try:
            san_desc.append(str(n.value))
        except Exception:
            san_desc.append(repr(n))
    logger.info(
        f"Generated self-signed TLS cert: {cert_p} SAN={','.join(san_desc)}",
        module="PhoneTLS",
    )
    return str(cert_p), str(key_p)
