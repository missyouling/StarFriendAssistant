"""Create and verify the sender's IP certificate without shell OpenSSL defaults."""
import argparse
import ipaddress
import os
import shutil
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID


def read_pair(folder, name):
    cert = x509.load_pem_x509_certificate((folder / f'{name}.crt').read_bytes())
    key = serialization.load_pem_private_key((folder / f'{name}.key').read_bytes(), password=None)
    public = cert.public_key()
    if (not isinstance(key, rsa.RSAPrivateKey) or not isinstance(public, rsa.RSAPublicKey) or
            public.public_numbers() != key.public_key().public_numbers()):
        raise ValueError(f'{name}.crt does not match {name}.key')
    return cert, key


def write_pem(path, contents, mode):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as file:
        temp = Path(file.name)
        try:
            os.fchmod(file.fileno(), mode)
            file.write(contents)
            file.close()
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)


def write_pair(folder, name, cert, key):
    write_pem(folder / f'{name}.key', key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()), 0o600)
    write_pem(folder / f'{name}.crt', cert.public_bytes(serialization.Encoding.PEM), 0o644)


def build_cert(key, name, issuer, now, days):
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    return (x509.CertificateBuilder().subject_name(subject).issuer_name(issuer.subject if issuer else subject)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=10)).not_valid_after(now + timedelta(days=days))
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False))


def key_usage(is_ca):
    return x509.KeyUsage(digital_signature=not is_ca, content_commitment=False, key_encipherment=not is_ca,
                         data_encipherment=False, key_agreement=False, key_cert_sign=is_ca, crl_sign=is_ca,
                         encipher_only=False, decipher_only=False)


def verify_ca(cert, now):
    cert.verify_directly_issued_by(cert)
    if (not cert.extensions.get_extension_for_class(x509.BasicConstraints).value.ca or
            not cert.extensions.get_extension_for_class(x509.KeyUsage).value.key_cert_sign or
            not cert.not_valid_before_utc <= now < cert.not_valid_after_utc - timedelta(days=30)):
        raise ValueError('Existing CA is not usable for signing')
    return cert.extensions.get_extension_for_class(x509.SubjectKeyIdentifier).value


def configure(folder, ip, *, rotate_ca=False):
    now = datetime.now(timezone.utc)
    if rotate_ca:
        backup = Path(tempfile.mkdtemp(prefix='tls-backup-', dir=folder))
        for name in ('ca.crt', 'ca.key', 'ca.srl', 'server.crt', 'server.key'):
            source = folder / name
            if source.is_file():
                shutil.copy2(source, backup / name)
        print(f'Previous TLS files backed up in {backup}')
    existing = (folder / 'ca.crt').exists() or (folder / 'ca.key').exists()
    if existing and not rotate_ca:
        try:
            ca, ca_key = read_pair(folder, 'ca')
            authority = verify_ca(ca, now)
        except (OSError, TypeError, ValueError, InvalidSignature, x509.ExtensionNotFound) as exc:
            raise ValueError('Existing CA failed validation. Rerun with WOL_PUSH_ROTATE_CA=1 to back it up and replace it.') from exc
    else:
        ca_key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
        ca = (build_cert(ca_key, 'WOL Push Sender CA', None, now, 3650)
              .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
              .add_extension(key_usage(True), critical=True).sign(ca_key, hashes.SHA256()))
        authority = verify_ca(ca, now)
        write_pair(folder, 'ca', ca, ca_key)
    try:
        current, _ = read_pair(folder, 'server')
        current.verify_directly_issued_by(ca)
        names = current.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        active_authority = current.extensions.get_extension_for_class(x509.AuthorityKeyIdentifier).value
        if (not rotate_ca and names.get_values_for_type(x509.IPAddress) == [ip] and
                active_authority.key_identifier == authority.digest and
                current.not_valid_before_utc <= now < current.not_valid_after_utc - timedelta(days=30)):
            return
    except (OSError, TypeError, ValueError, InvalidSignature, x509.ExtensionNotFound):
        pass
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    days = min(365, (ca.not_valid_after_utc - now).days)
    cert = (build_cert(key, str(ip), ca, now, days)
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ip)]), critical=False)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(key_usage(False), critical=True)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(authority), critical=False)
            .sign(ca_key, hashes.SHA256()))
    cert.verify_directly_issued_by(ca)
    write_pair(folder, 'server', cert, key)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('folder', type=Path)
    parser.add_argument('ipv4', type=ipaddress.IPv4Address)
    parser.add_argument('--rotate-ca', action='store_true')
    args = parser.parse_args()
    try:
        configure(args.folder, args.ipv4, rotate_ca=args.rotate_ca)
    except (OSError, ValueError) as exc:
        parser.exit(1, f'{exc}\n')
