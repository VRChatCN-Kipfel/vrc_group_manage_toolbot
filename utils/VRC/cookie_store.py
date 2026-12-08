"""Origin-scoped Cookie jars and private, single-file atomic persistence.

No filesystem access occurs until load/save is explicitly invoked. Legacy files
contain a bare auth value; v1 files retain CookieJar metadata (not credentials).
"""
import copy
from http.cookiejar import Cookie
import json
import os
from pathlib import Path
import uuid
from urllib.parse import urlsplit

import httpx


def auth_value(cookies, url):
    request = httpx.Request("GET", url)
    cookies.set_cookie_header(request)
    header = request.headers.get("cookie", "")
    return next((part.strip()[5:] for part in header.split(";")
                 if part.strip().startswith("auth=") and part.strip()[5:]), None)


def clone_jar(cookies):
    result = httpx.Cookies()
    for cookie in cookies.jar:
        result.jar.set_cookie(copy.copy(cookie))
    return result


def scoped_cookie(value, base_url):
    if not isinstance(value, str) or not value or len(value) > 4096 or any(
            ord(c) < 33 or ord(c) > 126 or c in ';,"\\' for c in value):
        raise ValueError("invalid cookie")
    origin = urlsplit(base_url)
    jar = httpx.Cookies()
    jar.jar.set_cookie(Cookie(0, "auth", value, None, False, origin.hostname,
                             False, False, "/", True, origin.scheme == "https",
                             None, True, None, None, {}, False))
    return jar


def _in_origin(cookie, base_url):
    host = urlsplit(base_url).hostname
    domain = cookie.domain.lstrip(".").lower()
    return bool(domain and (host == domain or
                (cookie.domain_specified and host.endswith("." + domain))))


def serialize(cookies, base_url):
    entries = []
    for c in cookies.jar:
        if c.name not in {"auth", "twoFactorAuth"} or c.is_expired() or not _in_origin(c, base_url):
            continue
        entries.append({key: getattr(c, key) for key in (
            "version", "name", "value", "port", "port_specified", "domain",
            "domain_specified", "domain_initial_dot", "path", "path_specified",
            "secure", "expires", "discard", "comment", "comment_url", "rfc2109")}
                       | {"rest": dict(c._rest)})
    return json.dumps({"version": 1, "cookies": entries}, ensure_ascii=True)


def deserialize(text, base_url):
    text = text.strip()
    if not text.startswith(("{", "[")):
        return scoped_cookie(text, base_url)
    data = json.loads(text)
    if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("cookies"), list):
        raise ValueError("invalid cookie store")
    jar = httpx.Cookies()
    for item in data["cookies"]:
        if not isinstance(item, dict) or item.get("name") not in {"auth", "twoFactorAuth"}:
            raise ValueError("invalid cookie entry")
        if not isinstance(item.get("value"), str) or not isinstance(item.get("domain"), str):
            raise ValueError("invalid cookie entry")
        if not isinstance(item.get("path"), str) or not item["path"].startswith("/"):
            raise ValueError("invalid cookie path")
        for key in ("secure", "discard", "domain_specified", "domain_initial_dot", "path_specified", "port_specified", "rfc2109"):
            if type(item.get(key)) is not bool:
                raise ValueError("invalid cookie metadata")
        if item.get("expires") is not None and type(item["expires"]) is not int:
            raise ValueError("invalid expiry")
        cookie = Cookie(**item)
        if not _in_origin(cookie, base_url):
            raise ValueError("foreign cookie")
        if not cookie.is_expired():
            jar.jar.set_cookie(cookie)
    return jar


def _private_fd(path):
    """Exclusive creation; Windows DACL permits only owner and LocalSystem."""
    if os.name != "nt":
        return os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    import ctypes
    from ctypes import wintypes
    import msvcrt
    class SECURITY_ATTRIBUTES(ctypes.Structure):
        _fields_ = [("nLength", wintypes.DWORD), ("lpSecurityDescriptor", wintypes.LPVOID),
                    ("bInheritHandle", wintypes.BOOL)]
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    convert = advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW
    convert.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(wintypes.LPVOID), ctypes.POINTER(wintypes.DWORD)]
    convert.restype = wintypes.BOOL
    create = kernel.CreateFileW
    create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                      ctypes.POINTER(SECURITY_ATTRIBUTES), wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    create.restype = wintypes.HANDLE
    descriptor = wintypes.LPVOID()
    if not convert("D:P(A;;FA;;;OW)(A;;FA;;;SY)", 1, ctypes.byref(descriptor), None):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        attributes = SECURITY_ATTRIBUTES(ctypes.sizeof(SECURITY_ATTRIBUTES), descriptor, False)
        handle = create(str(path), 0x40000000, 0, ctypes.byref(attributes), 1, 0x80, None)
        if handle == wintypes.HANDLE(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        return msvcrt.open_osfhandle(handle, os.O_WRONLY | os.O_BINARY)
    finally:
        kernel.LocalFree.argtypes = [wintypes.LPVOID]
        kernel.LocalFree(descriptor)


class CookieStore:
    def __init__(self, path, base_url):
        self.path = Path(path)
        self.base_url = base_url

    def load(self):
        if not self.path.exists():
            return httpx.Cookies()
        return deserialize(self.path.read_text(encoding="utf-8"), self.base_url)

    def save(self, cookies):
        payload = serialize(cookies, self.base_url)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Unique names avoid concurrent temporary-file collision. The final
        # replacement and caller's memory exchange must have no await between.
        name = self.path.with_name(self.path.name + "." + uuid.uuid4().hex + ".tmp")
        try:
            fd = _private_fd(name.absolute())
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, self.path)
        finally:
            name.unlink(missing_ok=True)
