"""Trust an explicitly provisioned server certificate for one extraction endpoint."""

import hashlib
import hmac
import ssl
from pathlib import Path
from urllib.parse import urlsplit


CERTIFICATE_FILE_ENV = 'KG_EXTRACTION_TLS_CERT_FILE'


def provisioned_certificate_path(base_url, directory):
    endpoint = urlsplit(base_url)
    if endpoint.scheme != 'https' or not endpoint.hostname:
        return None
    hostname = endpoint.hostname.encode('idna').decode('ascii').casefold()
    origin_key = hashlib.sha256(f'{hostname}:{endpoint.port or 443}'.encode('ascii')).hexdigest()
    return Path(directory) / f'{origin_key}.pem'


class PinnedCertificateContext(ssl.SSLContext):
    def __new__(cls, hostname, port, certificate):
        return super().__new__(cls, ssl.PROTOCOL_TLS_CLIENT)

    def __init__(self, hostname, port, certificate):
        self._hostname = hostname.encode('idna').decode('ascii').casefold()
        self._port = port
        self._fingerprint = hashlib.sha256(ssl.PEM_cert_to_DER_cert(certificate)).digest()
        # The provisioned leaf proves identity for a legacy certificate without a SAN.
        self.check_hostname = False
        self.load_verify_locations(cadata=certificate)
        self.verify_flags |= getattr(ssl, 'VERIFY_X509_PARTIAL_CHAIN', 0)

    def wrap_socket(self, sock, server_side=False, do_handshake_on_connect=True,
                    suppress_ragged_eofs=True, server_hostname=None, session=None):
        if (server_side or not do_handshake_on_connect or not server_hostname
                or server_hostname.casefold() != self._hostname or sock.getpeername()[1] != self._port):
            sock.close()
            raise ssl.SSLCertVerificationError('Pinned server certificate does not apply to this endpoint')
        connection = super().wrap_socket(sock, do_handshake_on_connect=True,
            suppress_ragged_eofs=suppress_ragged_eofs, server_hostname=server_hostname, session=session)
        peer = connection.getpeercert(binary_form=True)
        if not peer or not hmac.compare_digest(hashlib.sha256(peer).digest(), self._fingerprint):
            connection.close()
            raise ssl.SSLCertVerificationError('Peer certificate differs from the provisioned certificate')
        return connection


def pinned_tls_context(base_url, certificate_file):
    endpoint = urlsplit(base_url)
    if endpoint.scheme != 'https' or not endpoint.hostname:
        raise ValueError('固定证书仅适用于配置了主机名的 HTTPS 抽取地址')
    try:
        certificate = Path(certificate_file).read_text(encoding='ascii').strip()
        if certificate.count('-----BEGIN CERTIFICATE-----') != 1 or certificate.count('-----END CERTIFICATE-----') != 1:
            raise ValueError('Expected one PEM certificate')
        return PinnedCertificateContext(endpoint.hostname, endpoint.port or 443, certificate)
    except (OSError, ValueError) as exc:
        raise ValueError('无法加载抽取 TLS 证书，请检查路径和 PEM 格式') from exc
