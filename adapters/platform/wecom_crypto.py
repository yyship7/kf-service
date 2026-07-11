"""adapters.platform.wecom_crypto — 企业微信回调消息加解密（标准算法）。

企业微信/微信客服回调用 AES-256-CBC + PKCS7 padding + SHA1 签名。
参考企业微信官方加解密方案。用于 webhook：
  - verify_url(): URL 验证时解密 echostr
  - decrypt_msg(): 解密 POST 上来的加密消息体
  - 签名校验：sha1(sort(token, timestamp, nonce, encrypt))

依赖：pycryptodome
"""
from __future__ import annotations

import base64
import hashlib
import struct
import socket
from Crypto.Cipher import AES


class WeComCrypto:
    def __init__(self, token: str, aes_key: str, corp_id: str):
        self.token = token
        self.corp_id = corp_id
        # EncodingAESKey 是43位base64，解出32字节AES密钥
        self.aes_key = base64.b64decode(aes_key + "=")

    def _sign(self, timestamp: str, nonce: str, encrypt: str) -> str:
        arr = sorted([self.token, timestamp, nonce, encrypt])
        return hashlib.sha1("".join(arr).encode()).hexdigest()

    def check_signature(self, signature: str, timestamp: str, nonce: str, encrypt: str) -> bool:
        return self._sign(timestamp, nonce, encrypt) == signature

    def _decrypt(self, encrypt: str) -> str:
        cipher = AES.new(self.aes_key, AES.MODE_CBC, self.aes_key[:16])
        plain = cipher.decrypt(base64.b64decode(encrypt))
        # 去 PKCS7 padding
        pad = plain[-1]
        plain = plain[:-pad]
        # 结构: 16字节随机 + 4字节网络字节序msg长度 + msg + corpid
        msg_len = struct.unpack("!I", plain[16:20])[0]
        msg = plain[20:20 + msg_len].decode("utf-8")
        return msg

    def verify_url(self, signature: str, timestamp: str, nonce: str, echostr: str) -> str | None:
        """URL 验证：校验签名并解密 echostr，成功返回明文供原样回。"""
        if not self.check_signature(signature, timestamp, nonce, echostr):
            return None
        return self._decrypt(echostr)

    def decrypt_msg(self, signature: str, timestamp: str, nonce: str, encrypt: str) -> str | None:
        """解密 POST 消息体里的 <Encrypt>。"""
        if not self.check_signature(signature, timestamp, nonce, encrypt):
            return None
        return self._decrypt(encrypt)
