"""Implicit FTPS (port 990) upload to the Bambu A1.

Two Bambu-specific quirks retained from the original LAN uploader. Compatibility
with the currently installed printer firmware still needs a hardware check:

1. The control connection is TLS from the first byte (implicit FTPS), so the
   socket must be wrapped before the welcome banner is read. We do this in the
   ``sock`` setter, and wrap data connections in ``ntransfercmd``.

2. Bambu's FTP server never cleanly TLS-shuts the *data* connection, so the
   stdlib ``FTP_TLS.storbinary`` blocks forever in ``conn.unwrap()``. We send
   every block then skip ``unwrap()`` and go straight to ``voidresp()``.
   (RETR/download is unaffected; only STOR hangs.)
"""

from __future__ import annotations

import ftplib
import ssl
from pathlib import Path


class ImplicitFTP_TLS(ftplib.FTP_TLS):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._sock = None

    @property
    def sock(self):
        return self._sock

    @sock.setter
    def sock(self, value):
        if value is not None and not isinstance(value, ssl.SSLSocket):
            value = self.context.wrap_socket(value, server_hostname=self.host)
        self._sock = value

    def ntransfercmd(self, cmd, rest=None):
        # Data connections must also be TLS once PROT P is active.
        conn, size = ftplib.FTP.ntransfercmd(self, cmd, rest)
        if self._prot_p:
            session = getattr(self.sock, "session", None)
            conn = self.context.wrap_socket(
                conn, server_hostname=self.host, session=session
            )
        return conn, size

    def storbinary(self, cmd, fp, blocksize=8192, callback=None, rest=None):
        # Like FTP_TLS.storbinary but WITHOUT the trailing conn.unwrap()
        # that hangs against Bambu's server.
        self.voidcmd("TYPE I")
        with self.transfercmd(cmd, rest) as conn:
            while True:
                buf = fp.read(blocksize)
                if not buf:
                    break
                conn.sendall(buf)
                if callback:
                    callback(buf)
        return self.voidresp()


def upload(
    host: str,
    port: int,
    user: str,
    password: str,
    local_path: str | Path,
    remote_name: str | None = None,
    timeout: int = 120,
) -> tuple[str, int]:
    """Upload ``local_path`` to the SD card root. Returns (remote_name, size).

    The file lands at ``/<remote_name>`` so the MQTT start command can reference
    ``file:///sdcard/<remote_name>`` (avoids /model path-resolution issues).
    """
    local = Path(local_path)
    remote = remote_name or local.name
    if not remote or any(c in remote for c in "/\\\r\n"):
        raise ValueError("remote name must be a plain filename")

    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE  # printer ships a self-signed cert (CN = serial)

    ftp = ImplicitFTP_TLS(context=ctx, timeout=timeout)
    try:
        ftp.connect(host=host, port=port)
        ftp.login(user=user, passwd=password)
        ftp.prot_p()
        with local.open("rb") as f:
            ftp.storbinary(f"STOR /{remote}", f)
        size = ftp.size(f"/{remote}") or 0
    finally:
        try:
            ftp.quit()
        except Exception:
            ftp.close()
    return remote, size
