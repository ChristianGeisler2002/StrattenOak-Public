"""Per-user Windows DPAPI credentials; plaintext is never written to disk.

The caller supplies the configured secrets directory. Saving a credential does
not enable a provider, Telegram, spending, or any external operation.
"""
import ctypes
from ctypes import wintypes
import hashlib
import hmac
import json
import os
from pathlib import Path
import stat
import tempfile


PROVIDERS = ('openai', 'anthropic', 'telegram')
MAX_SECRET_BYTES = 4096
MAX_PLAINTEXT_BYTES = 16384
MAX_FILE_BYTES = 32768
HEADER = b'StrattenOak-DPAPI-v1\n'
_REPARSE_POINT = 0x400
_UI_FORBIDDEN = 0x1


class CredentialError(ValueError):
    """A bounded credential-store error containing no credential values."""


class _Blob(ctypes.Structure):
    _fields_ = [('cbData', wintypes.DWORD), ('pbData', ctypes.POINTER(ctypes.c_ubyte))]


def _provider(value):
    if type(value) is not str or value not in PROVIDERS:
        raise CredentialError('CREDENTIAL_PROVIDER_UNSUPPORTED')
    return value


def _secret(value):
    if type(value) is not str or not value or value != value.strip() or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise CredentialError('CREDENTIAL_VALUE_INVALID')
    try:
        encoded = value.encode('utf-8')
    except UnicodeError:
        raise CredentialError('CREDENTIAL_VALUE_INVALID') from None
    if len(encoded) > MAX_SECRET_BYTES:
        raise CredentialError('CREDENTIAL_VALUE_INVALID')
    return encoded


def _crypt(data, provider, *, decrypt=False):
    if os.name != 'nt':
        raise CredentialError('WINDOWS_DPAPI_REQUIRED')
    crypt32 = ctypes.WinDLL('crypt32', use_last_error=True)
    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    pointer = ctypes.POINTER(_Blob)
    crypt32.CryptProtectData.argtypes = [pointer, wintypes.LPCWSTR, pointer, ctypes.c_void_p,
                                       ctypes.c_void_p, wintypes.DWORD, pointer]
    crypt32.CryptProtectData.restype = wintypes.BOOL
    crypt32.CryptUnprotectData.argtypes = [pointer, ctypes.c_void_p, pointer, ctypes.c_void_p,
                                         ctypes.c_void_p, wintypes.DWORD, pointer]
    crypt32.CryptUnprotectData.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    buffer = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
    entropy = b'StrattenOak.CredentialStore.v1|' + provider.encode('ascii')
    entropy_buffer = (ctypes.c_ubyte * len(entropy)).from_buffer_copy(entropy)
    source = _Blob(len(data), buffer)
    additional = _Blob(len(entropy), entropy_buffer)
    output = _Blob()
    try:
        if decrypt:
            ok = crypt32.CryptUnprotectData(ctypes.byref(source), None, ctypes.byref(additional),
                                           None, None, _UI_FORBIDDEN, ctypes.byref(output))
        else:
            # No CRYPTPROTECT_LOCAL_MACHINE: only this Windows user's DPAPI
            # identity can decrypt. No interactive security prompt is used.
            ok = crypt32.CryptProtectData(ctypes.byref(source), 'Stratten Oak API credential',
                                         ctypes.byref(additional), None, None,
                                         _UI_FORBIDDEN, ctypes.byref(output))
        if not ok or not output.pbData or not 0 < output.cbData <= MAX_FILE_BYTES:
            raise CredentialError('CREDENTIAL_DECRYPTION_FAILED' if decrypt else 'CREDENTIAL_ENCRYPTION_FAILED')
        return ctypes.string_at(output.pbData, output.cbData)
    finally:
        ctypes.memset(buffer, 0, len(buffer))
        if output.pbData:
            ctypes.memset(output.pbData, 0, output.cbData)
            kernel32.LocalFree(ctypes.cast(output.pbData, ctypes.c_void_p))


def _check_entry(path, *, directory=False):
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & _REPARSE_POINT:
        raise CredentialError('CREDENTIAL_LINKED_PATH_DENIED')
    if directory:
        if not stat.S_ISDIR(info.st_mode):
            raise CredentialError('CREDENTIAL_DIRECTORY_REQUIRED')
    elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise CredentialError('CREDENTIAL_LINKED_FILE_DENIED')
    return info


class CredentialStore:
    providers = PROVIDERS

    def __init__(self, secret_dir):
        self.root = Path(secret_dir)
        if not self.root.is_absolute() or '..' in self.root.parts or str(self.root).startswith(('\\\\', '//')):
            raise CredentialError('LOCAL_ABSOLUTE_CREDENTIAL_DIRECTORY_REQUIRED')

    def __repr__(self):
        return '<CredentialStore user-scoped Windows DPAPI>'

    def _directory(self, *, create=False):
        missing = False
        for component in reversed((self.root, *self.root.parents)):
            try:
                _check_entry(component, directory=True)
            except FileNotFoundError:
                missing = True
                if create:
                    component.mkdir()
                    _check_entry(component, directory=True)
        return not missing or create

    def _path(self, provider):
        return self.root / (_provider(provider) + '.dpapi')

    def set(self, provider, value):
        provider = _provider(provider)
        encoded = _secret(value)
        payload = {'version': 1, 'provider': provider, 'value': value,
                   'sha256': hashlib.sha256(encoded).hexdigest()}
        plaintext = json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        ciphertext = HEADER + _crypt(plaintext, provider)
        if len(ciphertext) > MAX_FILE_BYTES:
            raise CredentialError('CREDENTIAL_ENCRYPTION_FAILED')
        temporary = None
        try:
            self._directory(create=True)
            path = self._path(provider)
            try:
                _check_entry(path)
            except FileNotFoundError:
                pass
            with tempfile.NamedTemporaryFile(mode='wb', prefix='.' + provider + '-', suffix='.next',
                                             dir=self.root, delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(ciphertext)
                stream.flush()
                os.fsync(stream.fileno())
            self._directory()
            _check_entry(temporary)
            try:
                _check_entry(path)
            except FileNotFoundError:
                pass
            os.replace(temporary, path)
            temporary = None
        except OSError:
            raise CredentialError('CREDENTIAL_STORAGE_UNAVAILABLE') from None
        finally:
            if temporary is not None:
                try:
                    _check_entry(temporary)
                    temporary.unlink()
                except (OSError, CredentialError):
                    pass

    def get(self, provider):
        provider = _provider(provider)
        try:
            if not self._directory():
                return None
            path = self._path(provider)
            try:
                info = _check_entry(path)
            except FileNotFoundError:
                return None
            if not len(HEADER) < info.st_size <= MAX_FILE_BYTES:
                raise CredentialError('CREDENTIAL_FILE_INVALID')
            with path.open('rb') as stream:
                actual = os.fstat(stream.fileno())
                if (actual.st_ino, actual.st_dev) != (info.st_ino, info.st_dev) or actual.st_nlink != 1:
                    raise CredentialError('CREDENTIAL_LINKED_FILE_DENIED')
                wire = stream.read(MAX_FILE_BYTES + 1)
            if len(wire) > MAX_FILE_BYTES or not wire.startswith(HEADER):
                raise CredentialError('CREDENTIAL_FILE_INVALID')
            plaintext = _crypt(wire[len(HEADER):], provider, decrypt=True)
            if len(plaintext) > MAX_PLAINTEXT_BYTES:
                raise CredentialError('CREDENTIAL_FILE_INVALID')
            try:
                payload = json.loads(plaintext)
            except (ValueError, UnicodeError, RecursionError):
                raise CredentialError('CREDENTIAL_FILE_INVALID') from None
            if (type(payload) is not dict or set(payload) != {'version', 'provider', 'value', 'sha256'}
                    or type(payload['version']) is not int or payload['version'] != 1
                    or payload['provider'] != provider or type(payload['sha256']) is not str
                    or len(payload['sha256']) != 64 or any(c not in '0123456789abcdef' for c in payload['sha256'])):
                raise CredentialError('CREDENTIAL_FILE_INVALID')
            value = payload['value']
            if not hmac.compare_digest(hashlib.sha256(_secret(value)).hexdigest(), payload['sha256']):
                raise CredentialError('CREDENTIAL_FILE_INVALID')
            return value
        except OSError:
            raise CredentialError('CREDENTIAL_STORAGE_UNAVAILABLE') from None

    def configured(self, provider):
        return self.get(provider) is not None

    def delete(self, provider):
        provider = _provider(provider)
        try:
            if not self._directory():
                return False
            path = self._path(provider)
            try:
                _check_entry(path)
            except FileNotFoundError:
                return False
            path.unlink()
            return True
        except OSError:
            raise CredentialError('CREDENTIAL_STORAGE_UNAVAILABLE') from None
