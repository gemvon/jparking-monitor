#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
捷停车云端监控（单次执行版，供 GitHub Actions 定时调用）

一次运行做三件事：
  1. 查询车牌的在停状态
  2. 与 state.json 里上次状态比对，发生 入场/出场 翻转 → Bark 推送
  3. 写回 state.json（workflow 会把它提交回仓库）

环境变量：
  JP_TOKEN  捷停车 sytToken（Actions secret）
  BARK_URL  Bark 推送地址，如 https://api.day.app/XXXXXXXX（Actions secret）
  CARS      车牌列表，逗号分隔，默认 粤-AW56Q5
"""
import base64
import hashlib
import json
import os
import random
import re
import sys
import time
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone

from Crypto.Cipher import AES
from Crypto.Util.Padding import pad

CST = timezone(timedelta(hours=8))
HERE = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(HERE, 'state.json')
SYNC_FILE = os.path.join(HERE, '.sync', 'token.enc')   # 手机 App 加密上传的最新 token

# ---- 与小程序一致的签名/加密（勿改） ----
SIGN_SALT = 'W9cE5d4q0df9GjeBaR16a5B56Z1V51i7'
AES_KEY = 'L2kJs2aH9zT3X9SF'
OPENID = 'ofjjT5IIeZmTePVPGXWhRCbR2HKQ'
URL = 'https://q.jparking.cn/orderquery-gateway/order/query/carno/pay/index'
UA = ('Mozilla/5.0 (Linux; Android 16; PJZ110 Build/BP2A.250605.031.A3; wv) '
      'AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/130.0.6723.103 '
      'Mobile Safari/537.36 MicroMessenger/8.0.50.2701(0x2800323B) WeChat/arm64 '
      'Weixin NetType/WIFI Language/zh_CN ABI/arm64 MiniProgramEnv/android')
REFERER = 'https://servicewechat.com/wx24b70f0ad2a9a89a/340/page-frame.html'

COOLDOWN_VERIFY_MIN = 45      # 123012 风控 → 冷却 45 分钟
COOLDOWN_TOKEN_HOURS = 6      # 6002 token 失效 → 冷却 6 小时，等人工更换


# ---------------------------------------------------------------- 签名
def sign_body(params):
    n = int(time.time() * 1000)
    nonce = str(int(random.random() * 1e7))[:7] + str(n)
    p = dict(params)
    p['signType'] = 'MD5'
    p['timestamp'] = n
    p['nonce'] = nonce
    items = ['%s=%s' % (k, p[k]) for k in sorted(p) if p[k] is not None]
    p['sign'] = hashlib.md5(('&'.join(items) + '&' + SIGN_SALT).encode('utf-8')).hexdigest().upper()
    raw = json.dumps(p, ensure_ascii=False, separators=(',', ':'))
    c = AES.new(AES_KEY.encode('utf-8'), AES.MODE_ECB)
    return {'data': c.encrypt(pad(raw.encode('utf-8'), 16)).hex().upper()}


# ---------------------------------------------------------------- 查询
def query(car_no, token):
    color = 'BLACK' if ('澳' in car_no or '港' in car_no) else 'BLUE'
    params = {
        'isNewReport': 1, 'userId': '', 'openId': OPENID, 'carNo': car_no,
        'plateColor': color, 'privacyOption': 1, 'longitude': '', 'latitude': '',
        'distance': 3000, 'verifyToken': '', 'isQuery': 1,
        'processId': 'A-MP-WEIXIN-%d-%s' % (int(time.time() * 1000), uuid.uuid4()),
    }
    headers = {
        'content-type': 'application/json;charset=UTF-8', 'token': token,
        'UC_ID': OPENID, 'applicationVersion': '1.5.1', 'User-Agent': UA,
        'Referer': REFERER,
    }
    req = urllib.request.Request(
        URL, data=json.dumps(sign_body(params)).encode('utf-8'), headers=headers, method='POST')
    with urllib.request.urlopen(req, timeout=25) as r:
        return json.loads(r.read().decode('utf-8', 'replace'))


def classify(resp):
    """返回 kind: in / out / verify / token / error，label 为展示文案"""
    code = str(resp.get('resultCode'))
    o = resp.get('obj') or {}
    if code == '120002':
        return 'out', '不在场'
    if code == '123012':
        return 'verify', '触发风控验证'
    if code == '6002':
        return 'token', 'token 失效'
    if code != '0':
        return 'error', ('失败 code=%s %s' % (code, (resp.get('message') or '').strip())).strip()
    ret = str(o.get('retcode'))
    if ret in ('5', '1004'):
        return 'in', '在场 · 月卡'
    if ret == '1019':
        return 'in', '在场 · 长租'
    if ret in ('2', '1002'):
        return 'in', '在场（订单待刷新）'
    if ret == '0':
        try:
            fee = float(o.get('totalFee') or 0)
        except (TypeError, ValueError):
            fee = 0.0
        return 'in', ('在场 · 待缴 %.2f 元' % fee) if fee > 0 else '在场 · 无需缴费'
    return 'in', '在场'


# ---------------------------------------------------------------- 通知
def _bark_bases():
    """支持多个推送地址：BARK_URL 内用换行 / 逗号 / 分号 / 空格分隔，全都会收到通知"""
    raw = os.environ.get('BARK_URL', '').strip()
    key = os.environ.get('BARK_KEY', '').strip()
    parts = [p.strip().rstrip('/') for p in re.split(r'[\s,;，；]+', raw) if p.strip()]
    bases = []
    for p in parts:
        if p.startswith('http://') or p.startswith('https://'):
            bases.append(p)
        else:
            bases.append('https://api.day.app/' + p)
    if not bases and key:
        bases.append('https://api.day.app/' + key)
    return bases


def bark(title, body):
    bases = _bark_bases()
    if not bases:
        print('[bark] 未配置 BARK_URL / BARK_KEY，跳过推送')
        return False
    ok = False
    for base in bases:
        target = '%s/%s/%s' % (base, urllib.parse.quote(title), urllib.parse.quote(body))
        try:
            with urllib.request.urlopen(target, timeout=15) as r:
                print('[bark] 推送 ok http=%s -> %s' % (r.status, base.split('/')[-1][:6] + '**'))
            ok = True
        except Exception as e:
            print('[bark] 推送失败 %r -> %s' % (e, base.split('/')[-1][:6] + '**'))
    return ok


# ---------------------------------------------------------------- 状态
def load_state():
    if not os.path.exists(STATE_FILE):
        return {}
    try:
        return json.load(open(STATE_FILE, encoding='utf-8'))
    except Exception:
        return {}


def save_state(st):
    with open(STATE_FILE, 'w', encoding='utf-8', newline='\n') as f:
        json.dump(st, f, ensure_ascii=False, indent=1, sort_keys=True)


def now_cst():
    return datetime.now(CST)


def jwt_remaining_days(token):
    try:
        p = token.split('.')[1]
        p += '=' * (-len(p) % 4)
        o = json.loads(base64.urlsafe_b64decode(p))
        exp = o.get('exp')
        return (exp - time.time()) / 86400.0 if exp else None
    except Exception:
        return None


def car_key(car):
    """state.json 里不存明文车牌（公开仓库）"""
    return hashlib.sha1(car.encode('utf-8')).hexdigest()[:12]


def mask_car(car):
    if len(car) <= 3:
        return '***'
    return car[:2] + '***' + car[-1]


def load_synced_token():
    """手机 App 上传的加密 token（.sync/token.enc）：AES-128-GCM，密钥 SYNC_KEY（32 位 hex）。

    文件格式：base64( nonce[12] || ciphertext || tag[16] )，明文是 JSON {"token": "...", "ts": ...}。
    解密失败/未配置时返回空串，调用方回落到 JP_TOKEN secret。
    """
    key_hex = os.environ.get('SYNC_KEY', '').strip()
    if not key_hex or not os.path.exists(SYNC_FILE):
        return ''
    try:
        blob = open(SYNC_FILE, 'rb').read()      # 原始字节：nonce[12] || ciphertext || tag[16]
        nonce, body = blob[:12], blob[12:]
        c = AES.new(bytes.fromhex(key_hex), AES.MODE_GCM, nonce=nonce)
        pt = c.decrypt_and_verify(body[:-16], body[-16:])
        tok = (json.loads(pt.decode('utf-8')).get('token') or '').strip()
        if tok:
            print('[sync] 使用 App 同步的最新 token（%d 字符，来自 .sync/token.enc）' % len(tok))
            return tok
    except Exception as e:
        print('[sync] 解密失败 %r，改用 JP_TOKEN' % (e,))
    return ''


# ---------------------------------------------------------------- 主流程
def main():
    token = load_synced_token() or os.environ.get('JP_TOKEN', '').strip()
    cars_raw = os.environ.get('CARS', '').strip()
    cars = [c.strip() for c in cars_raw.split(',') if c.strip()]
    st = load_state()
    now_ts = time.time()
    now = now_cst()
    today = now.strftime('%Y-%m-%d')
    stamp = now.strftime('%m-%d %H:%M:%S')

    if not token:
        print('[错误] 未设置 JP_TOKEN')
        return

    # 夜间降频：北京时间 0~6 点，每小时只查一次（按 state 记录的小时判断，
    # 即使 GitHub 把整点任务延迟到 :20 也照常查，不会整小时漏掉）
    night_slot = now.strftime('%Y-%m-%d %H')
    if 0 <= now.hour < 6 and st.get('nightSlot') == night_slot:
        print('[夜间] %s 跳过（本小时已查过）' % stamp)
        return

    # 冷却中
    if st.get('cooldownUntil', 0) > now_ts:
        left = int((st['cooldownUntil'] - now_ts) / 60)
        print('[冷却] 还需 %d 分钟，跳过本轮' % left)
        heartbeat(st, today)
        save_state(st)
        return

    st.setdefault('cars', {})
    st.setdefault('alerted', {})
    changed = False

    for car in cars:
        try:
            resp = query(car, token)
        except Exception as e:
            print('[网络] %s 查询异常 %r' % (mask_car(car), e))
            continue
        kind, label = classify(resp)
        ck = car_key(car)
        prev = st['cars'].get(ck, {})
        prev_in = prev.get('in')          # True / False / None

        if kind in ('in', 'out'):
            is_in = (kind == 'in')
            st['cars'][ck] = {
                'in': is_in, 'label': label,
                'since': prev['since'] if prev_in == is_in else now.strftime('%Y-%m-%d %H:%M'),
                'checked': stamp,
            }
            changed = True
            if prev_in is None:
                # 首次记录：发一条初始状态，确认监控在工作
                bark('🚗 %s 监控已启动' % car,
                     '状态：%s\n查询时间：%s\n之后车辆进出会通知你' % (label, stamp))
            elif prev_in != is_in:
                if is_in:
                    bark('🚗 %s 已入场' % car,
                         '状态：%s\n查询时间：%s\n上次：不在场' % (label, stamp))
                else:
                    bark('🅿️ %s 已出场' % car,
                         '状态：%s\n查询时间：%s\n上次：%s' % (label, stamp, prev.get('label', '在场')))
            else:
                print('[%s] %s（无变化）' % (mask_car(car), label))
        elif kind == 'verify':
            st['cooldownUntil'] = now_ts + COOLDOWN_VERIFY_MIN * 60
            st['cars'].setdefault(ck, {})['checked'] = stamp
            changed = True
            last = st['alerted'].get('verify', 0)
            if now_ts - last > 6 * 3600:
                st['alerted']['verify'] = now_ts
                bark('⚠️ 捷停车触发风控',
                     '查询时间：%s\n状态：触发人机验证，冷却 %d 分钟' % (stamp, COOLDOWN_VERIFY_MIN))
        elif kind == 'token':
            st['cooldownUntil'] = now_ts + COOLDOWN_TOKEN_HOURS * 3600
            st['cars'].setdefault(ck, {})['checked'] = stamp
            changed = True
            last = st['alerted'].get('token', 0)
            if now_ts - last > 12 * 3600:
                st['alerted']['token'] = now_ts
                bark('⚠️ 捷停车 token 已失效',
                     '查询时间：%s\n状态：返回 6002\n请打开微信捷停车小程序查一次车，之后自动续上' % stamp)
        else:
            print('[%s] %s' % (mask_car(car), label))
            st['cars'].setdefault(ck, {})['checked'] = stamp
            changed = True

    # token 到期体检：剩余 < 3 天，每天提醒一次
    days = jwt_remaining_days(token)
    if days is not None and days < 3:
        if st['alerted'].get('expire_day') != today:
            st['alerted']['expire_day'] = today
            bark('⏳ 捷停车 token 快过期',
                 '查询时间：%s\n状态：剩余 %.1f 天，到期前打开一次小程序即可自动续上' % (stamp, days))
            changed = True
        print('[token] 剩余 %.1f 天' % days)

    if 0 <= now.hour < 6:
        st['nightSlot'] = night_slot
        changed = True

    # 心跳：保证仓库每天有 commit，schedule 不会被 GitHub 停用
    if heartbeat(st, today):
        changed = True

    if changed:
        save_state(st)
        print('[state] 已写 state.json')
    else:
        print('[state] 无变化')


def heartbeat(st, today):
    if st.get('heartbeat') != today:
        st['heartbeat'] = today
        return True
    return False


if __name__ == '__main__':
    try:
        main()
    except Exception as e:
        print('[致命] %r' % (e,))
        sys.exit(1)
