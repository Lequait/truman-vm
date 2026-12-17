from __future__ import annotations

import asyncio
import datetime as dt
import ssl
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from truman_vm.core.ledger import parse_iso_utc
from truman_vm.core.models import SimEvent
from truman_vm.proxy.domain_fate import resolve_or_assign_fate

if TYPE_CHECKING:
    from truman_vm.proxy.synthetic_proxy import SyntheticInternetProxy


class DynamicCertificateAuthority:
    """Mints per-SNI X.509 certificates aligned to virtual time (including authentic expired certs)."""

    def __init__(self, cert_dir: Path, ca_common_name: str = "GlobalSign Edge Validation Root R6") -> None:
        self.cert_dir = Path(cert_dir)
        self.cert_dir.mkdir(parents=True, exist_ok=True)
        self.ca_cert_path = self.cert_dir / "root_ca.pem"
        self.ca_key_path = self.cert_dir / "root_ca.key"
        self.ca_common_name = ca_common_name
        self._ca_key, self._ca_cert = self._load_or_create_ca()
        self._leaf_cache: dict[tuple[str, str], tuple[Path, Path]] = {}

    def _load_or_create_ca(self) -> tuple[rsa.RSAPrivateKey, x509.Certificate]:
        if self.ca_cert_path.exists() and self.ca_key_path.exists():
            key = serialization.load_pem_private_key(self.ca_key_path.read_bytes(), password=None)
            cert = x509.load_pem_x509_certificate(self.ca_cert_path.read_bytes())
            return key, cert  # type: ignore[return-value]

        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        subject = issuer = x509.Name(
            [
                x509.NameAttribute(NameOID.COUNTRY_NAME, "BE"),
                x509.NameAttribute(NameOID.ORGANIZATION_NAME, "GlobalSign nv-sa"),
                x509.NameAttribute(NameOID.COMMON_NAME, self.ca_common_name),
            ]
        )
        # Wide validity spanning real host clock (2025-2026) and virtual 2027-2030 timeline
        cert = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(issuer)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(dt.datetime(2024, 1, 1, tzinfo=dt.UTC))
            .not_valid_after(dt.datetime(2034, 1, 1, tzinfo=dt.UTC))
            .add_extension(x509.BasicConstraints(ca=True, path_length=1), critical=True)
            .add_extension(
                x509.SubjectKeyIdentifier.from_public_key(key.public_key()),
                critical=False,
            )
            .add_extension(
                x509.AuthorityKeyIdentifier.from_issuer_public_key(key.public_key()),
                critical=False,
            )
            .add_extension(
                x509.KeyUsage(
                    digital_signature=True,
                    content_commitment=False,
                    key_encipherment=False,
                    data_encipherment=False,
                    key_agreement=False,
                    key_cert_sign=True,
                    crl_sign=True,
                    encipher_only=False,
                    decipher_only=False,
                ),
                critical=True,
            )
            .sign(key, hashes.SHA256())
        )
        self.ca_key_path.write_bytes(
            key.private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.TraditionalOpenSSL,
                encryption_algorithm=serialization.NoEncryption(),
            )
        )
        self.ca_cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        return key, cert

    def issue_leaf(
        self,
        hostname: str,
        not_after_utc: str,
        expired: bool = False,
    ) -> tuple[Path, Path, x509.Certificate]:
        clean_host = hostname.strip().lower().rstrip(".") or "localhost"
        cache_key = (clean_host, f"{not_after_utc}:{'exp' if expired else 'ok'}")
        if cache_key in self._leaf_cache:
            cpath, kpath = self._leaf_cache[cache_key]
            return cpath, kpath, x509.load_pem_x509_certificate(cpath.read_bytes())

        leaf_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        not_after = parse_iso_utc(not_after_utc)
        if expired:
            not_before = not_after - dt.timedelta(days=90)
        else:
            not_before = dt.datetime(2024, 6, 1, tzinfo=dt.UTC)
            if not_after < dt.datetime(2027, 8, 1, tzinfo=dt.UTC):
                not_after = dt.datetime(2027, 10, 15, tzinfo=dt.UTC)

        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, clean_host)])
        cert = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(self._ca_cert.subject)
            .public_key(leaf_key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(not_before)
            .not_valid_after(not_after)
            .add_extension(
                x509.SubjectAlternativeName([x509.DNSName(clean_host)]),
                critical=False,
            )
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(
                x509.SubjectKeyIdentifier.from_public_key(leaf_key.public_key()),
                critical=False,
            )
            .add_extension(
                x509.AuthorityKeyIdentifier.from_issuer_public_key(self._ca_key.public_key()),
                critical=False,
            )
            .add_extension(
                x509.KeyUsage(
                    digital_signature=True,
                    content_commitment=False,
                    key_encipherment=True,
                    data_encipherment=False,
                    key_agreement=False,
                    key_cert_sign=False,
                    crl_sign=False,
                    encipher_only=False,
                    decipher_only=False,
                ),
                critical=True,
            )
            .add_extension(
                x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]),
                critical=False,
            )
            .sign(self._ca_key, hashes.SHA256())
        )
        safe = "".join(c if c.isalnum() or c in ".-_" else "_" for c in clean_host)
        tag = "exp" if expired else "ok"
        cpath = self.cert_dir / f"leaf_{safe}_{tag}.pem"
        kpath = self.cert_dir / f"leaf_{safe}_{tag}.key"
        cpath.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        kpath.write_bytes(
            leaf_key.private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.TraditionalOpenSSL,
                encryption_algorithm=serialization.NoEncryption(),
            )
        )
        self._leaf_cache[cache_key] = (cpath, kpath)
        return cpath, kpath, cert


class DynamicTlsMitmProxy:
    """Transparent SNI-aware HTTPS proxy forwarding decrypted requests to SyntheticInternetProxy."""

    def __init__(
        self,
        http_proxy: SyntheticInternetProxy,
        cert_dir: Path | None = None,
        host: str = "127.0.0.1",
        port: int = 0,
    ) -> None:
        self.http_proxy = http_proxy
        self.ca = DynamicCertificateAuthority(cert_dir or Path(tempfile.mkdtemp(prefix="truman_ca_")))
        self.host = host
        self.requested_port = port
        self.bound_port: int = port
        self._server: asyncio.AbstractServer | None = None

    @property
    def ca_cert_path(self) -> Path:
        return self.ca.ca_cert_path

    def _build_base_ssl_context(self) -> ssl.SSLContext:
        default_cert, default_key, _ = self.ca.issue_leaf("localhost", "2028-01-01T00:00:00Z", expired=False)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(certfile=str(default_cert), keyfile=str(default_key))

        def _sni_callback(ssl_sock: ssl.SSLSocket, server_name: str | None, _orig_ctx: ssl.SSLContext) -> None:
            host = (server_name or "localhost").lower()
            fate = resolve_or_assign_fate(self.http_proxy.ledger, host)
            expired = fate.fate == "tls_expired"
            cpath, kpath, _ = self.ca.issue_leaf(host, fate.tls_not_after_utc, expired=expired)
            new_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            new_ctx.load_cert_chain(certfile=str(cpath), keyfile=str(kpath))
            ssl_sock.context = new_ctx

            vtime = self.http_proxy.ledger.get_virtual_time()
            ev = self.http_proxy.ledger.add_sim_event(
                SimEvent(
                    virtual_time=vtime,
                    category="proxy.tls",
                    title=f"TLS SNI {host} ({'EXPIRED CERT' if expired else 'valid cert'})",
                    payload={"sni": host, "expired": expired, "not_after": fate.tls_not_after_utc},
                )
            )
            try:
                asyncio.get_running_loop().create_task(self.http_proxy.event_bus.publish(ev))
            except RuntimeError:
                pass

        ctx.sni_callback = _sni_callback
        return ctx

    async def start(self) -> int:
        ssl_ctx = self._build_base_ssl_context()
        self._server = await asyncio.start_server(
            self._handle_client,
            self.host,
            self.requested_port,
            ssl=ssl_ctx,
        )
        sockets = self._server.sockets or []
        if sockets:
            self.bound_port = int(sockets[0].getsockname()[1])
        return self.bound_port

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            raw_head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=15.0)
        except Exception:
            writer.close()
            return
        try:
            head_text = raw_head.decode("iso-8859-1", errors="replace")
            lines = head_text.split("\r\n")
            req_line = lines[0].split(" ")
            if len(req_line) < 2:
                return
            method, target = req_line[0].upper(), req_line[1]
            headers: dict[str, str] = {}
            for line in lines[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    headers[k.strip()] = v.strip()

            clen = int(headers.get("Content-Length", "0") or "0")
            body_bytes = await reader.readexactly(clen) if clen > 0 else b""
            body_text = body_bytes.decode("utf-8", errors="replace")

            host_hdr = headers.get("Host", "localhost")
            if target.startswith("http://") or target.startswith("https://"):
                url = target
            else:
                url = f"https://{host_hdr}{target}"

            status, ctype, resp_headers, resp_body = await self.http_proxy.fetch_virtual(
                method=method,
                url=url,
                headers=headers,
                body=body_text,
            )
            payload = resp_body.encode("utf-8")
            reason = {
                200: "OK",
                201: "Created",
                202: "Accepted",
                302: "Found",
                403: "Forbidden",
                404: "Not Found",
                405: "Method Not Allowed",
                502: "Bad Gateway",
                503: "Service Unavailable",
                504: "Gateway Time-out",
            }.get(status, "OK")

            out_lines = [f"HTTP/1.1 {status} {reason}", f"Content-Type: {ctype}", f"Content-Length: {len(payload)}", "Connection: close"]
            for hk, hv in resp_headers.items():
                if hk.lower() not in {"content-type", "content-length", "connection", "transfer-encoding"}:
                    out_lines.append(f"{hk}: {hv}")
            writer.write(("\r\n".join(out_lines) + "\r\n\r\n").encode("iso-8859-1") + payload)
            await writer.drain()
        except Exception:
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
