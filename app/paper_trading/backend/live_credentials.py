"""Store Binance credentials in the local macOS Keychain."""
from __future__ import annotations

import codecs
import ctypes as ct
import hashlib
import os
import re
import sys
from contextlib import ExitStack
from pathlib import Path


_NOT_FOUND = -25300
_DUPLICATE = -25299
_UTF8 = 0x08000100
_MAX_FIELD_LENGTH = 1024


class CredentialError(ValueError):
    """A credential that cannot safely be stored or read."""


def _validate_fields(key, secret):
    for field in (key, secret):
        if not isinstance(field, str) or not re.fullmatch(r"[!-~]{1,1024}", field):
            raise CredentialError("币安 API Key 或 Secret 格式无效")


def _function(library, name, result, *args):
    function = getattr(library, name)
    function.restype = result
    function.argtypes = args
    return function


def _constant(library, name):
    return ct.c_void_p.in_dll(library, name).value


class _MacOSKeychain:
    def __init__(self):
        security = ct.CDLL("/System/Library/Frameworks/Security.framework/Security")
        foundation = ct.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        ref = ct.c_void_p
        ref_out = ct.POINTER(ref)
        size = ct.c_long
        status = ct.c_int32
        self.copy_matching = _function(security, "SecItemCopyMatching", status, ref, ref_out)
        self.add = _function(security, "SecItemAdd", status, ref, ref_out)
        self.update = _function(security, "SecItemUpdate", status, ref, ref)
        self.release = _function(foundation, "CFRelease", None, ref)
        self.string = _function(foundation, "CFStringCreateWithCString", ref, ref, ct.c_char_p, ct.c_uint32)
        self.data_no_copy = _function(foundation, "CFDataCreateWithBytesNoCopy", ref, ref, ref, size, ref)
        self.type_id = _function(foundation, "CFGetTypeID", ct.c_ulong, ref)
        self.data_type_id = _function(foundation, "CFDataGetTypeID", ct.c_ulong)
        self.data_length = _function(foundation, "CFDataGetLength", size, ref)
        self.data_bytes = _function(foundation, "CFDataGetBytePtr", ref, ref)
        self.dictionary = _function(foundation, "CFDictionaryCreate", ref, ref, ref_out, ref_out, size, ref, ref)
        self.dictionary_keys = ct.addressof(ref.in_dll(foundation, "kCFTypeDictionaryKeyCallBacks"))
        self.dictionary_values = ct.addressof(ref.in_dll(foundation, "kCFTypeDictionaryValueCallBacks"))
        self.no_deallocator = _constant(foundation, "kCFAllocatorNull")
        self.true = _constant(foundation, "kCFBooleanTrue")
        self.match_limit = _constant(security, "kSecMatchLimit")
        self.match_one = _constant(security, "kSecMatchLimitOne")
        self.item_class = _constant(security, "kSecClass")
        self.generic_password = _constant(security, "kSecClassGenericPassword")
        self.service = _constant(security, "kSecAttrService")
        self.account = _constant(security, "kSecAttrAccount")
        self.return_data = _constant(security, "kSecReturnData")
        self.value_data = _constant(security, "kSecValueData")

    def _managed(self, stack, value):
        if not value:
            raise CredentialError("无法创建 macOS 钥匙串请求")
        stack.callback(self.release, value)
        return value

    def _dictionary(self, stack, entries):
        keys = (ct.c_void_p * len(entries))(*entries)
        values = (ct.c_void_p * len(entries))(*entries.values())
        return self._managed(stack, self.dictionary(
            None, keys, values, len(entries), self.dictionary_keys, self.dictionary_values,
        ))

    def _query(self, stack, service, environment):
        return {
            self.item_class: self.generic_password,
            self.service: self._managed(stack, self.string(None, service.encode("ascii"), _UTF8)),
            self.account: self._managed(stack, self.string(None, environment.encode("ascii"), _UTF8)),
        }

    @staticmethod
    def _check_status(status):
        if status in (-25291, -25293, -25307, -25308, -34018):
            raise CredentialError("无法访问 macOS 钥匙串，请检查登录钥匙串是否解锁及允许访问")
        if status:
            raise CredentialError("macOS 钥匙串操作失败（状态 {}）".format(status))

    def read(self, service, environment):
        with ExitStack() as stack:
            attributes = self._query(stack, service, environment)
            attributes.update({self.match_limit: self.match_one, self.return_data: self.true})
            query = self._dictionary(stack, attributes)
            result = ct.c_void_p()
            status = self.copy_matching(query, ct.byref(result))
            if result.value:
                stack.callback(self.release, result.value)
            if status == _NOT_FOUND:
                return None
            self._check_status(status)
            if not result.value or self.type_id(result) != self.data_type_id():
                raise CredentialError("macOS 钥匙串中的币安凭据格式无效")
            length = self.data_length(result)
            address = self.data_bytes(result)
            if not address or not 3 <= length <= 2 * _MAX_FIELD_LENGTH + 1:
                raise CredentialError("macOS 钥匙串中的币安凭据格式无效")
            buffer = (ct.c_ubyte * length)()
            try:
                ct.memmove(buffer, address, length)
                delimiter = next((index for index, byte in enumerate(buffer) if byte == 10), None)
                if delimiter is None:
                    raise CredentialError("macOS 钥匙串中的币安凭据格式无效")
                view = memoryview(buffer).cast("B")
                key = codecs.ascii_decode(view[:delimiter])[0]
                secret = codecs.ascii_decode(view[delimiter + 1:])[0]
                _validate_fields(key, secret)
                return key, secret
            except UnicodeDecodeError:
                raise CredentialError("macOS 钥匙串中的币安凭据格式无效") from None
            finally:
                ct.memset(buffer, 0, length)

    def write(self, service, environment, key, secret):
        length = len(key) + len(secret) + 1
        buffer = (ct.c_ubyte * length)()
        try:
            for index, char in enumerate(key):
                buffer[index] = ord(char)
            buffer[len(key)] = 10
            for index, char in enumerate(secret, start=len(key) + 1):
                buffer[index] = ord(char)
            with ExitStack() as stack:
                attributes = self._query(stack, service, environment)
                query = self._dictionary(stack, attributes)
                value = self._managed(stack, self.data_no_copy(None, buffer, length, self.no_deallocator))
                change = self._dictionary(stack, {self.value_data: value})
                status = self.update(query, change)
                if status == _NOT_FOUND:
                    item = self._dictionary(stack, {**attributes, self.value_data: value})
                    status = self.add(item, None)
                    if status == _DUPLICATE:
                        status = self.update(query, change)
                self._check_status(status)
        finally:
            ct.memset(buffer, 0, length)


class CredentialVault:
    def __init__(self, runtime):
        self.supported = sys.platform == "darwin"
        namespace = hashlib.sha256(os.fsencode(Path(runtime).resolve())).hexdigest()
        self._service = "com.my-quant.binance-futures." + namespace
        self._backend = None

    def _keychain(self, environment):
        if environment not in ("demo", "production"):
            raise CredentialError("币安凭据环境必须为 demo 或 production")
        if not self.supported:
            raise CredentialError("当前系统没有 macOS 钥匙串，请通过服务端环境变量提供币安凭据")
        if self._backend is None:
            try:
                self._backend = _MacOSKeychain()
            except (OSError, ValueError, AttributeError):
                raise CredentialError("无法加载 macOS 钥匙串") from None
        return self._backend

    def load(self, environment):
        return self._keychain(environment).read(self._service, environment)

    def store(self, environment, key, secret):
        _validate_fields(key, secret)
        self._keychain(environment).write(self._service, environment, key, secret)
