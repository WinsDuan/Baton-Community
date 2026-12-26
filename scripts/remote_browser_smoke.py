"""Pin the loopback test browser to the certificate of its own test gateway."""
import base64
import hashlib
import hmac
import ssl
from urllib.parse import urlsplit

from cryptography import x509
from cryptography.hazmat.primitives import serialization


def browser_spki(gateway):
    address = urlsplit(gateway.url)
    # Retrieve the peer certificate without sending application bytes. The host object
    # supplies its fingerprint out of band. A mismatch aborts before launching Edge.
    pem = ssl.get_server_certificate((address.hostname, address.port), timeout=5)
    der = ssl.PEM_cert_to_DER_cert(pem)
    expected = bytes.fromhex(gateway.fingerprint.replace(":", ""))
    if not hmac.compare_digest(hashlib.sha256(der).digest(), expected):
        raise RuntimeError("TLS certificate differs from the local gateway")
    public_key = x509.load_der_x509_certificate(der).public_key()
    spki = public_key.public_bytes(serialization.Encoding.DER,
                                  serialization.PublicFormat.SubjectPublicKeyInfo)
    return base64.b64encode(hashlib.sha256(spki).digest()).decode("ascii")
