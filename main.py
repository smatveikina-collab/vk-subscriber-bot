# -*- coding: utf-8 -*-
"""VK community membership monitor. Python 3, standard library only."""
import csv
import os
import json
import sqlite3
import secrets
import ssl
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import urlopen
from urllib.error import URLError, HTTPError

DATA_DIR = Path(os.environ.get('DATA_DIR', '/app/data'))
MSK = timezone(timedelta(hours=3))
INTERVAL = 60
VERSION = '5.199'

class VKError(Exception):
    pass

def api(token, method, **params):
    data = urlencode({**params, 'access_token': token, 'v': VERSION}).encode()
    with urlopen('https://api.vk.com/method/' + method, data=data, timeout=30) as r:
        obj = json.load(r)
    if 'error' in obj:
        raise VKError('VK API: код ' + str(obj['error'].get('error_code', '?')))
    return obj['response']

def members(token, group):
    ids = set()
    offset = 0
    expected = None
    while True:
        result = api(token, 'groups.getMembers', group_id=group, count=1000, offset=offset, sort='id_asc')
        count, items = int(result['count']), result['items']
        if expected is None:
            expected = count
        if count != expected or not isinstance(items, list):
            raise VKError('Список изменился во время загрузки. Повторим проверку.')
        if any(type(x) is not int or x <= 0 for x in items):
            raise VKError('Неожиданный формат списка. История не изменена.')
        ids.update(items)
        offset += len(items)
        if offset >= expected:
            break
        if not items:
            raise VKError('Получен неполный список. История не изменена.')
        time.sleep(0.35)
    if len(ids) != expected or offset != expected:
        raise VKError('Получен неполный список. История не изменена.')
    return ids

def names(token, ids):
    out = {}
    ordered = sorted(ids)
    for i in range(0, len(ordered), 100):
        try:
            result = api(token, 'users.get', user_ids=','.join(map(str, ordered[i:i+100])))
            for u in result:
                out[int(u['id'])] = (u.get('first_name', '') + ' ' + u.get('last_name', '')).strip()
        except Exception:
            pass  # IDs and profile links remain available.
        time.sleep(0.35)
    return out

def setup(db):
    db.executescript('''CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
    CREATE TABLE IF NOT EXISTS members (id INTEGER PRIMARY KEY);
    CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY, checked_at TEXT, action TEXT, uid INTEGER, name TEXT, link TEXT, watched TEXT);
    CREATE TABLE IF NOT EXISTS notification_queue (event_id INTEGER PRIMARY KEY, peer_id INTEGER NOT NULL, random_id INTEGER NOT NULL, total INTEGER NOT NULL);''')

def watched_ids():
    path = DATA_DIR / 'mutual_ids.txt'
    if not path.exists():
        return set()
    return {int(s.strip()) for s in path.read_text(encoding='utf-8-sig').splitlines() if s.strip().isascii() and s.strip().isdigit()}

def update(db, current, get_names, watched, admin=None):
    old = {r[0] for r in db.execute('SELECT id FROM members')}
    initialized = db.execute("SELECT 1 FROM meta WHERE key='initialized'").fetchone() is not None
    changes = []
    if initialized:
        added, removed = current-old, old-current
        known = get_names(added | removed) if added or removed else {}
        now = datetime.now(MSK).isoformat(timespec='seconds')
        for action, ids in [('Нет в списке подписчиков', removed), ('Новый подписчик', added)]:
            for uid in sorted(ids):
                changes.append((now, action, uid, known.get(uid) or f'id{uid}', f'https://vk.com/id{uid}', 'Да' if uid in watched else 'Нет'))
    with db:
        for change in changes:
            event_id = db.execute('INSERT INTO events(checked_at,action,uid,name,link,watched) VALUES(?,?,?,?,?,?)', change).lastrowid
            if admin:
                db.execute('INSERT INTO notification_queue VALUES(?,?,?,?)', (event_id, admin, secrets.randbelow(2147483646)+1, len(current)))
        db.execute('DELETE FROM members')
        db.executemany('INSERT INTO members(id) VALUES(?)', ((i,) for i in sorted(current)))
        db.execute("INSERT OR REPLACE INTO meta VALUES('initialized','1')")
    return initialized, changes

def safe(s):
    return "'"+s if isinstance(s,str) and s[:1] in ('=', '+', '-', '@', '\t', '\r', '\n') else s

def export(db, path):
    temp = path.with_suffix('.tmp')
    with temp.open('w', encoding='utf-8-sig', newline='') as f:
        writer = csv.writer(f, delimiter=';')
        writer.writerow(['Время обнаружения', 'Событие', 'ID', 'Имя', 'Профиль', 'В списке взаимных'])
        for row in db.execute('SELECT checked_at,action,uid,name,link,watched FROM events ORDER BY id'):
            writer.writerow([safe(x) for x in row])
    temp.replace(path)

def error_text(e):
    if isinstance(e, HTTPError):
        return f'HTTP {e.code}'
    if isinstance(e, URLError):
        if isinstance(e.reason, ssl.SSLCertVerificationError):
            return f'SSL: проверка сертификата не пройдена (код {e.reason.verify_code})'
        return 'Ошибка сети: '+type(e.reason).__name__
    if isinstance(e, VKError):
        return str(e)
    return type(e).__name__

def send_vk(token, admin, message, random_id=None):
    return api(token, 'messages.send', peer_id=admin,
               random_id=random_id or secrets.randbelow(2147483646)+1,
               message=message, dont_parse_links=1)

def message_error(e):
    detail = error_text(e)
    if detail == 'VK API: код 901':
        return detail + ' — разреши сообщения сообщества со своей личной страницы.'
    if detail in ('VK API: код 7', 'VK API: код 15', 'VK API: код 27'):
        return detail + ' — проверь права ключа на сообщения и настройки сообщества.'
    return detail

def deliver(db, token, admin):
    rows = db.execute('''SELECT q.event_id,q.random_id,q.total,e.checked_at,e.action,e.name,e.link,e.watched
                         FROM notification_queue q JOIN events e ON e.id=q.event_id
                         WHERE q.peer_id=? ORDER BY q.event_id LIMIT 30''', (admin,)).fetchall()
    for event_id, rid, total, checked, action, name, link, watched in rows:
        title = '🟢 Новый подписчик' if action == 'Новый подписчик' else '🔴 Нет в списке подписчиков (возможная отписка)'
        msg = f'{title}\n\n{name}\n{link}\n\nОбнаружено: {checked[:19].replace("T", " ")}\nВсего подписчиков: {total}'
        if watched == 'Да':
            msg += '\n⚠ В списке взаимных подписок'
        try:
            send_vk(token, admin, msg, rid)
        except Exception as e:
            print('Уведомление пока не отправлено:', message_error(e), flush=True)
            print('Оно сохранено в очереди; повторим при следующей проверке.', flush=True)
            break
        with db:
            db.execute('DELETE FROM notification_queue WHERE event_id=?', (event_id,))
        print('Уведомление в ВК отправлено.', flush=True)
        time.sleep(0.35)

def positive_id(name):
    value = os.environ.get(name, '').strip()
    if not value.isascii() or not value.isdecimal() or int(value) <= 0:
        raise ValueError(f'Укажи положительный числовой {name} в переменных окружения.')
    return int(value)

def main():
    print('VK BOT 5.0 | Bothost', flush=True)
    group = positive_id('VK_GROUP_ID')
    admin = positive_id('VK_ADMIN_ID')
    token = os.environ.get('VK_TOKEN', '').strip()
    if not token:
        raise ValueError('Укажи VK_TOKEN в переменных окружения.')
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    dbpath = DATA_DIR / f'vk_members_{group}.sqlite3'
    report = DATA_DIR / f'vk_changes_{group}.csv'
    print('База данных:', dbpath, flush=True)
    with sqlite3.connect(dbpath) as db:
        setup(db)
        # Send a single test message per recipient after successful delivery.
        test_key = f'test_sent_{admin}'
        if not db.execute('SELECT 1 FROM meta WHERE key=?', (test_key,)).fetchone():
            try:
                send_vk(token, admin, '✅ Бот контроля подписчиков подключён. Здесь будут уведомления ВК.')
                with db:
                    db.execute('INSERT OR REPLACE INTO meta VALUES(?, ?)', (test_key, '1'))
                print('Тестовое сообщение в ВК отправлено.', flush=True)
            except Exception as e:
                print('Тестовое сообщение не отправлено:', message_error(e), flush=True)
                print('Отслеживание продолжится. Проверь разрешение сообщений.', flush=True)
        print('Отслеживание запущено. Проверка примерно раз в 60 секунд.', flush=True)
        while True:
            try:
                current = members(token, group)
                initialized, changes = update(db, current, lambda ids: names(token, ids), watched_ids(), admin)
                if not initialized:
                    print(f'Первый список сохранён: {len(current)} подписчиков.', flush=True)
                else:
                    print(f'{datetime.now(MSK):%H:%M:%S} | Подписчиков: {len(current)} | Изменений: {len(changes)}', flush=True)
                    for row in changes:
                        print(f'{row[1]}: {row[3]} | {row[4]}', flush=True)
                try:
                    export(db, report)
                except OSError:
                    print('Не удалось обновить CSV. История в базе сохранена.', flush=True)
            except Exception as e:
                print('Проверка не завершена:', error_text(e), '— повтор через 60 сек.', flush=True)
            deliver(db, token, admin)
            time.sleep(INTERVAL)

if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        print('Бот остановлен. История сохранена.', flush=True)
    except ValueError as e:
        print('Ошибка настройки:', str(e), flush=True)
        raise SystemExit(1)
    except Exception as e:
        print('Ошибка запуска:', error_text(e), flush=True)
        raise SystemExit(1)
