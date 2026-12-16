"""Hikvision NVR helper (stdlib only): list IP-camera channels over ISAPI and build RTSP URLs.

Used by the platform so admins can add cameras from a recorder with one click instead of typing RTSP URLs.
Credentials are passed in by the caller and never logged.
"""
from __future__ import annotations

import re
import urllib.error
import urllib.request
from urllib.parse import quote

TIMEOUT = 10


class NvrError(Exception):
    pass


def _fetch(host, port, user, password, path):
    url = f'http://{host}:{port}{path}'
    mgr = urllib.request.HTTPPasswordMgrWithDefaultRealm()
    mgr.add_password(None, url, user, password)
    opener = urllib.request.build_opener(urllib.request.HTTPDigestAuthHandler(mgr), urllib.request.HTTPBasicAuthHandler(mgr))
    try:
        with opener.open(url, timeout=TIMEOUT) as resp:
            return resp.read(4 * 1024 * 1024).decode('utf-8', 'replace')
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            raise NvrError('NVR отклонил логин или пароль') from None
        raise NvrError(f'NVR ответил HTTP {exc.code}') from None
    except (urllib.error.URLError, OSError, TimeoutError):
        raise NvrError(f'NVR {host}:{port} недоступен') from None


def _tags(xml, name):
    return re.findall(rf'<{name}(?:\s[^>]*)?>(.*?)</{name}>', xml, re.S)


def _first(xml, name, default=''):
    found = _tags(xml, name)
    return found[0].strip() if found else default


def device_info(host, port, user, password):
    xml = _fetch(host, port, user, password, '/ISAPI/System/deviceInfo')
    return {k: _first(xml, k) for k in ('deviceName', 'model', 'serialNumber', 'firmwareVersion')}


def list_channels(host, port, user, password):
    """[{'channel': 1, 'name': 'KPP_Vxod', 'ip': '192.168.1.155', 'online': True, 'model': '...'}] of IP channels."""
    xml = _fetch(host, port, user, password, '/ISAPI/ContentMgmt/InputProxy/channels')
    channels = []
    for block in _tags(xml, 'InputProxyChannel'):
        cid = _first(block, 'id')
        if not cid.isdigit():
            continue
        channels.append({'channel': int(cid), 'name': _first(block, 'name'), 'ip': _first(block, 'ipAddress'),
                         'model': _first(block, 'model'), 'online': None})
    try:
        status = _fetch(host, port, user, password, '/ISAPI/ContentMgmt/InputProxy/channels/status')
        online = {int(_first(b, 'id')): _first(b, 'online') == 'true'
                  for b in _tags(status, 'InputProxyChannelStatus') if _first(b, 'id').isdigit()}
        for ch in channels:
            ch['online'] = online.get(ch['channel'])
    except NvrError:
        pass  # older firmware: status is optional
    return sorted(channels, key=lambda c: c['channel'])


def stream_encrypted(host, port, user, password):
    """True when Hik-Connect stream encryption is on: third-party decoders then get garbage frames."""
    try:
        xml = _fetch(host, port, user, password, '/ISAPI/System/Network/EZVIZ')
    except NvrError:
        return None
    value = _first(xml, 'streamEncrypteEnabled') or _first(xml, 'streamEncryptEnabled')
    return {'true': True, 'false': False}.get(value)


def rtsp_url(host, rtsp_port, user, password, channel, stream='main'):
    """Hikvision RTSP: /Streaming/Channels/<channel><01 main | 02 sub>."""
    suffix = '01' if stream == 'main' else '02'
    return (f'rtsp://{quote(user, safe="")}:{quote(password, safe="")}@{host}:{int(rtsp_port)}'
            f'/Streaming/Channels/{int(channel)}{suffix}')


def sdk_url(host, sdk_port, http_port, user, password, channel, stream='main'):
    """Source for the AI worker's Hikvision SDK bridge (decrypts Hik-Connect encrypted streams): hik://.../<channel>."""
    return (f'hik://{quote(user, safe="")}:{quote(password, safe="")}@{host}:{int(sdk_port)}/{int(channel)}'
            f'?stream={"main" if stream == "main" else "sub"}&http={int(http_port)}')


def redact(url):
    return re.sub(r'((?:rtsps?|hik)://[^:/@\s]+:)[^/\s]*@', r'\1***@', url or '')  # up to the LAST '@' before the path


def scan(host, port, user, password):
    """Everything the panel's «Каналы» dialog needs, in one call. Raises NvrError."""
    return {'device': device_info(host, port, user, password),
            'channels': list_channels(host, port, user, password),
            'stream_encrypted': stream_encrypted(host, port, user, password)}
