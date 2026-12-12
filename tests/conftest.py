import shutil
import ssl
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest


@dataclass(frozen=True)
class TlsCert:
    """A self-signed certificate for 127.0.0.1 and localhost, issued by `issuer`."""

    cert: Path
    key: Path
    issuer: str

    def server_context(self) -> ssl.SSLContext:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(self.cert, self.key)
        return context


def make_cert(directory: Path, issuer: str) -> TlsCert:
    if shutil.which("openssl") is None:
        pytest.skip("openssl is needed to make a test certificate")
    cert, key = directory / "cert.pem", directory / "key.pem"
    config = directory / "openssl.cnf"
    config.write_text(
        "[req]\ndistinguished_name=dn\nx509_extensions=ext\nprompt=no\n"
        f"[dn]\nO={issuer}\nCN={issuer} Test CA\n"
        "[ext]\nsubjectAltName=IP:127.0.0.1,DNS:localhost\nbasicConstraints=critical,CA:TRUE\n"
    )
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
         "-keyout", str(key), "-out", str(cert), "-config", str(config)],
        check=True, capture_output=True,
    )  # fmt: skip
    return TlsCert(cert, key, issuer)


@pytest.fixture(scope="session")
def tls_cert(tmp_path_factory: pytest.TempPathFactory) -> TlsCert:
    """A certificate from an ordinary issuer named "Example Trust"."""
    return make_cert(tmp_path_factory.mktemp("tls"), "Example Trust")


@pytest.fixture(scope="session")
def intercepting_cert(tmp_path_factory: pytest.TempPathFactory) -> TlsCert:
    """A certificate whose issuer names an antivirus that inspects TLS traffic."""
    return make_cert(tmp_path_factory.mktemp("tls-avast"), "Avast Web/Mail Shield Root")
