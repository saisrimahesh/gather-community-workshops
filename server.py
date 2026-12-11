from __future__ import annotations

import hashlib
import hmac
import json
import logging
import threading
import os
import secrets
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from http.cookies import SimpleCookie
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent
DATABASE = Path(os.environ.get('GATHER_DATABASE', str(Path(os.environ['LOCALAPPDATA']) / 'Gather' / 'gather.db')))
HOST = '127.0.0.1'
PORT = int(os.environ.get('GATHER_PORT', '8000'))
LOGGER = logging.getLogger('gather.http')
LOGIN_LIMIT = 5
LOGIN_WINDOW_SECONDS = 900
_LOGIN_ATTEMPTS = {}
_LOGIN_LOCK = threading.Lock()
SESSION_DAYS = 7
FALLBACK_PHOTO = 'photo-1493106641515-6b5631de4bb9'
EVENT_SEEDS = [
    ('pottery','Hand-built pottery for beginners','Art & making',2,10,'Clay House Studio · Downtown',38,4,'photo-1578749556568-bc2c40e68b61'),
    ('bread','A little sourdough, a lot of joy','Food & drink',4,11,'The Bread Room · Eastside',24,6,'photo-1509440159596-0249088772ff'),
    ('photo','Film photography walkabout','Photography',7,9,'Meet at Juniper Park',18,8,'photo-1452587925148-ce544e77e70d'),
    ('paint','Wildflowers in watercolor','Art & making',8,14,'Fern & Finch · North Loop',32,5,'photo-1513364776144-60967b0f800f'),
    ('pasta','Pasta by hand (and by heart)','Food & drink',10,12,'Little Olive Kitchen',42,3,'photo-1556761223-4c4282c73f77'),
    ('garden','Tiny balcony herb garden','Nature',13,10,'Common Ground Nursery',28,7,'photo-1416879595882-3373a0480b5b'),
    ('flowers','Seasonal flower arranging','Nature',18,13,'Bloom Workshop · West End',35,6,'photo-1490750967868-88aa4486c946'),
    ('sketch','Sketchbook morning at the cafe','Art & making',21,9,'Corner Cup · Riverside',15,10,'photo-1513364776144-60967b0f800f')
]


def connect():
    db = sqlite3.connect(DATABASE, timeout=10)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA foreign_keys=ON')
    return db


def password_hash(password, salt=None):
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1, dklen=64)
    return salt, digest


def safe_user(row):
    return {key: row[key] for key in ('id','email','name','city','about','role')}


def initialize_database():
    DATABASE.parent.mkdir(parents=True, exist_ok=True)
    with connect() as db:
        db.executescript('''
          CREATE TABLE IF NOT EXISTS users(
            id INTEGER PRIMARY KEY, email TEXT UNIQUE COLLATE NOCASE NOT NULL,
            name TEXT NOT NULL, city TEXT NOT NULL DEFAULT '', about TEXT NOT NULL DEFAULT '',
            role TEXT NOT NULL CHECK(role IN ('attendee','organizer','admin')),
            password_salt BLOB NOT NULL, password_hash BLOB NOT NULL, created_at TEXT NOT NULL);
          CREATE TABLE IF NOT EXISTS sessions(
            token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            expires_at TEXT NOT NULL);
          CREATE TABLE IF NOT EXISTS events(
            id TEXT PRIMARY KEY, name TEXT NOT NULL, category TEXT NOT NULL, starts_at TEXT NOT NULL,
            location TEXT NOT NULL, price_cents INTEGER NOT NULL CHECK(price_cents>=0),
            capacity INTEGER NOT NULL CHECK(capacity>0), available INTEGER NOT NULL CHECK(available>=0),
            photo TEXT NOT NULL, status TEXT NOT NULL CHECK(status IN ('pending','approved','rejected')),
            host_id INTEGER REFERENCES users(id), created_at TEXT NOT NULL);
          CREATE TABLE IF NOT EXISTS bookings(
            id TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id),
            event_id TEXT NOT NULL REFERENCES events(id), seats INTEGER NOT NULL CHECK(seats>0),
            amount_cents INTEGER NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL);
          CREATE TABLE IF NOT EXISTS payments(
            id TEXT PRIMARY KEY, booking_id TEXT UNIQUE NOT NULL REFERENCES bookings(id),
            method TEXT NOT NULL CHECK(method IN ('test_card','cash_at_event')),
            status TEXT NOT NULL, amount_cents INTEGER NOT NULL, reference TEXT NOT NULL, created_at TEXT NOT NULL);
          CREATE INDEX IF NOT EXISTS bookings_by_user ON bookings(user_id);
          CREATE INDEX IF NOT EXISTS events_public_date ON events(status,starts_at);
        ''')
        event_columns = {row['name'] for row in db.execute('PRAGMA table_info(events)')}
        if 'cancelled_at' not in event_columns:
            db.execute('ALTER TABLE events ADD COLUMN cancelled_at TEXT')
        booking_columns = {row['name'] for row in db.execute('PRAGMA table_info(bookings)')}
        if 'checked_in_at' not in booking_columns:
            db.execute('ALTER TABLE bookings ADD COLUMN checked_in_at TEXT')
        duplicates = db.execute("SELECT user_id,event_id,MIN(created_at) AS first_created FROM bookings WHERE status='confirmed' GROUP BY user_id,event_id HAVING COUNT(*)>1").fetchall()
        for duplicate in duplicates:
            extras = db.execute("SELECT id,seats FROM bookings WHERE user_id=? AND event_id=? AND status='confirmed' AND created_at>?",(duplicate['user_id'],duplicate['event_id'],duplicate['first_created'])).fetchall()
            for booking in extras:
                db.execute("UPDATE bookings SET status='cancelled_duplicate' WHERE id=?",(booking['id'],))
                db.execute("UPDATE events SET available=MIN(capacity,available+?) WHERE id=?",(booking['seats'],duplicate['event_id']))
                db.execute("UPDATE payments SET status='cancelled_duplicate' WHERE booking_id=?",(booking['id'],))
        db.execute("CREATE UNIQUE INDEX IF NOT EXISTS one_active_booking_per_user_event ON bookings(user_id,event_id) WHERE status='confirmed'")
        if db.execute('SELECT COUNT(*) FROM events').fetchone()[0] == 0:
            now = datetime.now(timezone.utc)
            for event in EVENT_SEEDS:
                event_id,name,category,days,hour,location,price,seats,photo = event
                starts = (now + timedelta(days=days)).replace(hour=hour,minute=0,second=0,microsecond=0)
                db.execute('''INSERT INTO events(id,name,category,starts_at,location,price_cents,capacity,available,photo,status,host_id,created_at,cancelled_at) VALUES(?,?,?,?,?,?,?,?,?,'approved',NULL,?,NULL)''',
                    (event_id,name,category,starts.isoformat(),location,price*100,seats,seats,photo,now.isoformat()))
        # Optional admin bootstrap: set these variables before the first server start.
        email = os.environ.get('GATHER_ADMIN_EMAIL','').strip().lower()
        password = os.environ.get('GATHER_ADMIN_PASSWORD','')
        if email and len(password) >= 12 and not db.execute('SELECT 1 FROM users WHERE email=?',(email,)).fetchone():
            salt,digest = password_hash(password)
            db.execute('''INSERT INTO users(email,name,role,password_salt,password_hash,created_at)
                          VALUES(?, 'Gather Admin','admin',?,?,?)''',
                (email,salt,digest,datetime.now(timezone.utc).isoformat()))


class GatherHandler(SimpleHTTPRequestHandler):
    server_version = 'GatherLocal/1.0'

    def log_message(self, template, *args):
        LOGGER.info('%s %s - %s', self.client_address[0], self.log_date_time_string(), template % args)

    def json_response(self, data, status=200, headers=None):
        if status >= 400 and isinstance(data, dict) and isinstance(data.get('error'), str):
            data = {'error': {'code': f'HTTP_{status}', 'message': data['error']}}
        payload = json.dumps(data,ensure_ascii=False).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type','application/json; charset=utf-8')
        self.send_header('Content-Length',str(len(payload)))
        self.send_header('Cache-Control','no-store')
        for key,value in (headers or {}).items(): self.send_header(key,value)
        self.end_headers()
        self.wfile.write(payload)

    def read_json(self):
        length = int(self.headers.get('Content-Length','0'))
        if length > 65536: raise ValueError('Request is too large')
        return json.loads(self.rfile.read(length) or b'{}')

    def current_user(self):
        cookie = SimpleCookie(self.headers.get('Cookie',''))
        session = cookie.get('gather_session')
        if not session: return None
        token_hash = hashlib.sha256(session.value.encode()).hexdigest()
        with connect() as db:
            return db.execute('''SELECT users.* FROM sessions JOIN users ON users.id=sessions.user_id
                WHERE sessions.token_hash=? AND sessions.expires_at>?''',
                (token_hash,datetime.now(timezone.utc).isoformat())).fetchone()

    def require_user(self, roles=None):
        user = self.current_user()
        if not user:
            self.json_response({'error':'Sign in to continue'},401)
            return None
        if roles and user['role'] not in roles:
            self.json_response({'error':'You do not have permission'},403)
            return None
        return user

    def session_cookie(self,user_id):
        token = secrets.token_urlsafe(32)
        token_hash = hashlib.sha256(token.encode()).hexdigest()
        expires = datetime.now(timezone.utc)+timedelta(days=SESSION_DAYS)
        with connect() as db:
            db.execute('INSERT INTO sessions VALUES(?,?,?)',(token_hash,user_id,expires.isoformat()))
        return {'Set-Cookie':f'gather_session={token}; HttpOnly; SameSite=Strict; Path=/; Max-Age={SESSION_DAYS*86400}'}

    def do_GET(self):
        path = urlparse(self.path).path
        if path == '/api/health': return self.json_response({'ok':True,'database':'sqlite'})
        if path == '/api/me':
            user = self.current_user()
            return self.json_response({'user':safe_user(user) if user else None})
        if path == '/api/events':
            now = datetime.now(timezone.utc).isoformat()
            with connect() as db:
                rows = db.execute("SELECT * FROM events WHERE status='approved' AND cancelled_at IS NULL AND starts_at>? ORDER BY starts_at",(now,)).fetchall()
            return self.json_response({'events':[dict(row) for row in rows]})
        if path == '/api/bookings':
            user = self.require_user()
            if user is None: return
            with connect() as db:
                rows = db.execute('''SELECT b.id,b.event_id,b.seats,b.amount_cents,b.status,b.created_at,
                    e.name,e.starts_at,e.location,p.method,p.status AS payment_status FROM bookings b
                    JOIN events e ON e.id=b.event_id LEFT JOIN payments p ON p.booking_id=b.id
                    WHERE b.user_id=? ORDER BY b.created_at DESC''',(user['id'],)).fetchall()
            return self.json_response({'bookings':[dict(row) for row in rows]})
        if path == '/api/host/events':
            user = self.require_user(['organizer','admin'])
            if user is None: return
            with connect() as db:
                rows = db.execute('SELECT * FROM events WHERE host_id=? ORDER BY created_at DESC',(user['id'],)).fetchall()
            return self.json_response({'events':[dict(row) for row in rows]})
        if path.startswith('/api/host/events/') and path.endswith('/bookings'):
            user = self.require_user(['organizer','admin'])
            if user is None: return
            event_id = path.split('/')[-2]
            with connect() as db:
                if user['role'] == 'admin':
                    event = db.execute('SELECT id FROM events WHERE id=?',(event_id,)).fetchone()
                else:
                    event = db.execute('SELECT id FROM events WHERE id=? AND host_id=?',(event_id,user['id'])).fetchone()
                if not event: return self.json_response({'error':'Workshop not found or you do not own it'},404)
                rows = db.execute("SELECT b.id,b.seats,b.status,b.checked_in_at,u.name FROM bookings b JOIN users u ON u.id=b.user_id WHERE b.event_id=? AND b.status='confirmed' ORDER BY b.created_at",(event_id,)).fetchall()
            return self.json_response({'bookings':[dict(row) for row in rows]})
        if path == '/api/admin/events':
            user = self.require_user(['admin'])
            if user is None: return
            with connect() as db: rows = db.execute('SELECT * FROM events ORDER BY created_at DESC').fetchall()
            return self.json_response({'events':[dict(row) for row in rows]})
        if path in ('/','/index.html'):
            page = (ROOT/'index.html').read_bytes()
            self.send_response(200); self.send_header('Content-Type','text/html; charset=utf-8')
            self.send_header('Content-Length',str(len(page))); self.end_headers(); return self.wfile.write(page)
        return self.json_response({'error':'Not found'},404)

    def do_POST(self):
        path = urlparse(self.path).path
        try: data = self.read_json()
        except (ValueError,json.JSONDecodeError): return self.json_response({'error':'Invalid request data'},400)

        if path == '/api/register':
            email = str(data.get('email','')).strip().lower()
            name = str(data.get('name','')).strip()
            password = str(data.get('password',''))
            role = data.get('role','attendee')
            if not email or '@' not in email or not name or len(password)<10:
                return self.json_response({'error':'Enter your name, a valid email, and a password of at least 10 characters'},400)
            if role not in ('attendee','organizer'):
                return self.json_response({'error':'Choose attendee or organizer'},400)
            salt,digest = password_hash(password)
            try:
                with connect() as db:
                    cursor = db.execute('''INSERT INTO users(email,name,role,password_salt,password_hash,created_at)
                        VALUES(?,?,?,?,?,?)''',(email,name,role,salt,digest,datetime.now(timezone.utc).isoformat()))
                    user_id = cursor.lastrowid
            except sqlite3.IntegrityError:
                return self.json_response({'error':'An account with that email already exists'},409)
            with connect() as db: user = db.execute('SELECT * FROM users WHERE id=?',(user_id,)).fetchone()
            return self.json_response({'user':safe_user(user)},201,self.session_cookie(user_id))

        if path == '/api/login':
            email = str(data.get('email','')).strip().lower()
            password = str(data.get('password',''))
            bucket = f'{self.client_address[0]}:{email[:254]}'
            now_monotonic = __import__('time').monotonic()
            with _LOGIN_LOCK:
                attempts = [stamp for stamp in _LOGIN_ATTEMPTS.get(bucket,[]) if now_monotonic-stamp < LOGIN_WINDOW_SECONDS]
                if len(attempts) >= LOGIN_LIMIT:
                    _LOGIN_ATTEMPTS[bucket] = attempts
                    return self.json_response({'error':'Too many sign-in attempts. Try again in 15 minutes.'},429,{'Retry-After':str(LOGIN_WINDOW_SECONDS)})
            with connect() as db: user = db.execute('SELECT * FROM users WHERE email=?',(email,)).fetchone()
            valid = False
            if user:
                _,candidate = password_hash(password,user['password_salt'])
                valid = hmac.compare_digest(candidate,user['password_hash'])
            if not valid:
                with _LOGIN_LOCK: _LOGIN_ATTEMPTS.setdefault(bucket,[]).append(now_monotonic)
                return self.json_response({'error':'Email or password is incorrect'},401)
            with _LOGIN_LOCK: _LOGIN_ATTEMPTS.pop(bucket,None)
            return self.json_response({'user':safe_user(user)},200,self.session_cookie(user['id']))

        if path == '/api/logout':
            cookie = SimpleCookie(self.headers.get('Cookie',''))
            session = cookie.get('gather_session')
            if session:
                token_hash = hashlib.sha256(session.value.encode()).hexdigest()
                with connect() as db: db.execute('DELETE FROM sessions WHERE token_hash=?',(token_hash,))
            return self.json_response({'ok':True},200,{'Set-Cookie':'gather_session=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0'})

        if path == '/api/events':
            user = self.require_user(['organizer','admin'])
            if user is None: return
            name = str(data.get('name','')).strip()
            category = str(data.get('category','')).strip()
            location = str(data.get('location','')).strip()
            try:
                price = round(float(data.get('price',0))*100)
                seats = int(data.get('seats',0))
                days = int(data.get('days',7))
            except (TypeError,ValueError): return self.json_response({'error':'Price, seats and date must be numeric'},400)
            if not name or not category or not location or price<0 or seats<1 or days<1:
                return self.json_response({'error':'Complete all workshop fields'},400)
            event_id = 'hosted-'+uuid.uuid4().hex[:12]
            starts = (datetime.now(timezone.utc)+timedelta(days=days)).replace(hour=10,minute=0,second=0,microsecond=0)
            with connect() as db:
                db.execute('''INSERT INTO events(id,name,category,starts_at,location,price_cents,capacity,available,photo,status,host_id,created_at)
                    VALUES(?,?,?,?,?,?,?,?,?,'pending',?,?)''',
                    (event_id,name,category,starts.isoformat(),location,price,seats,seats,FALLBACK_PHOTO,user['id'],datetime.now(timezone.utc).isoformat()))
            return self.json_response({'id':event_id,'status':'pending'},201)

        if path == '/api/bookings':
            user = self.require_user()
            if user is None: return
            event_id = str(data.get('event_id',''))
            method = data.get('payment_method')
            try: seats = int(data.get('seats',0))
            except (TypeError,ValueError): return self.json_response({'error':'Choose a valid seat count'},400)
            if method not in ('test_card','cash_at_event'):
                return self.json_response({'error':'Choose a payment option'},400)
            if not 1<=seats<=10: return self.json_response({'error':'Choose 1 to 10 seats'},400)
            booking_id = uuid.uuid4().hex
            now = datetime.now(timezone.utc).isoformat()
            try:
                with connect() as db:
                    db.execute('BEGIN IMMEDIATE')
                    event = db.execute("SELECT * FROM events WHERE id=? AND status='approved' AND cancelled_at IS NULL AND starts_at>?",(event_id,now)).fetchone()
                    if not event:
                        db.rollback(); return self.json_response({'error':'Workshop is unavailable'},404)
                    if seats>event['available']:
                        db.rollback(); return self.json_response({'error':'Not enough seats remain'},409)
                    amount = event['price_cents']*seats
                    db.execute('UPDATE events SET available=available-? WHERE id=?',(seats,event_id))
                    db.execute("INSERT INTO bookings(id,user_id,event_id,seats,amount_cents,status,created_at) VALUES(?,?,?,?,?,?,?)",(booking_id,user['id'],event_id,seats,amount,'confirmed',now))
                    payment_status = 'simulated_paid' if method=='test_card' else 'pay_at_event'
                    db.execute('INSERT INTO payments VALUES(?,?,?,?,?,?,?)',
                        (uuid.uuid4().hex,booking_id,method,payment_status,amount,'demo_'+uuid.uuid4().hex[:12],now))
                    db.commit()
            except sqlite3.IntegrityError:
                return self.json_response({'error':'You already have an active booking for this workshop'},409)
            except sqlite3.Error:
                return self.json_response({'error':'Could not save the booking'},500)
            return self.json_response({'booking_id':booking_id,'amount_cents':amount,'payment_status':payment_status,
                'message':'Demo payment recorded. No real charge was made.'},201)

        parts = path.strip('/').split('/')
        if len(parts) == 5 and parts[:3] == ['api','host','bookings'] and parts[4] == 'checkin':
            user = self.require_user(['organizer','admin'])
            if user is None: return
            booking_id = parts[3]
            now = datetime.now(timezone.utc).isoformat()
            with connect() as db:
                db.execute('BEGIN IMMEDIATE')
                if user['role'] == 'admin':
                    booking = db.execute("SELECT b.checked_in_at FROM bookings b JOIN events e ON e.id=b.event_id WHERE b.id=? AND b.status='confirmed' AND e.cancelled_at IS NULL",(booking_id,)).fetchone()
                else:
                    booking = db.execute("SELECT b.checked_in_at FROM bookings b JOIN events e ON e.id=b.event_id WHERE b.id=? AND b.status='confirmed' AND e.cancelled_at IS NULL AND e.host_id=?",(booking_id,user['id'])).fetchone()
                if not booking:
                    db.rollback(); return self.json_response({'error':'Active booking not found or you do not own its workshop'},404)
                if booking['checked_in_at']:
                    db.commit(); return self.json_response({'ok':True,'status':'already_checked_in','checked_in_at':booking['checked_in_at']})
                db.execute('UPDATE bookings SET checked_in_at=? WHERE id=?',(now,booking_id))
                db.commit()
            return self.json_response({'ok':True,'status':'checked_in','checked_in_at':now})
        if path.startswith('/api/admin/events/') and path.endswith('/approve'):
            user = self.require_user(['admin'])
            if user is None: return
            event_id = path.split('/')[-2]
            with connect() as db: result = db.execute("UPDATE events SET status='approved' WHERE id=? AND status='pending'",(event_id,))
            if result.rowcount == 0: return self.json_response({'error':'Pending event not found'},404)
            return self.json_response({'ok':True,'status':'approved'})
        return self.json_response({'error':'Not found'},404)

    def do_DELETE(self):
        path = urlparse(self.path).path
        parts = path.strip('/').split('/')
        if len(parts) == 3 and parts[:2] == ['api','bookings']:
            user = self.require_user()
            if user is None: return
            booking_id = parts[2]
            try:
                with connect() as db:
                    db.execute('BEGIN IMMEDIATE')
                    booking = db.execute('SELECT * FROM bookings WHERE id=? AND user_id=? AND status=\'confirmed\'',(booking_id,user['id'])).fetchone()
                    if not booking:
                        db.rollback(); return self.json_response({'error':'Active booking not found'},404)
                    event = db.execute('SELECT cancelled_at,starts_at FROM events WHERE id=?',(booking['event_id'],)).fetchone()
                    if event and datetime.fromisoformat(event['starts_at']) <= datetime.now(timezone.utc)+timedelta(hours=24):
                        db.rollback(); return self.json_response({'error':'Reservations can only be cancelled at least 24 hours before the workshop'},409)
                    db.execute("UPDATE bookings SET status='cancelled_by_guest' WHERE id=?",(booking_id,))
                    if event and not event['cancelled_at']:
                        db.execute('UPDATE events SET available=MIN(capacity, available+?) WHERE id=?',(booking['seats'],booking['event_id']))
                    db.execute("UPDATE payments SET status=CASE WHEN method='test_card' THEN 'demo_refund_recorded' ELSE 'cancelled_by_guest' END WHERE booking_id=?",(booking_id,))
                    db.commit()
            except sqlite3.Error:
                return self.json_response({'error':'Could not cancel the reservation'},500)
            return self.json_response({'ok':True,'status':'cancelled_by_guest','message':'Reservation cancelled. Demo payment status updated; no real refund was processed.'})
        if len(parts) == 4 and parts[:3] == ['api','host','events']:
            user = self.require_user(['organizer','admin'])
            if user is None: return
            event_id = parts[3]
            now = datetime.now(timezone.utc).isoformat()
            try:
                with connect() as db:
                    db.execute('BEGIN IMMEDIATE')
                    if user['role'] == 'admin':
                        workshop = db.execute('SELECT * FROM events WHERE id=? AND cancelled_at IS NULL',(event_id,)).fetchone()
                    else:
                        workshop = db.execute('SELECT * FROM events WHERE id=? AND host_id=? AND cancelled_at IS NULL',(event_id,user['id'])).fetchone()
                    if not workshop:
                        db.rollback(); return self.json_response({'error':'Active workshop not found or you do not own it'},404)
                    db.execute("UPDATE events SET cancelled_at=?, available=capacity WHERE id=?",(now,event_id))
                    db.execute("UPDATE bookings SET status='cancelled_by_host' WHERE event_id=? AND status='confirmed'",(event_id,))
                    db.execute("UPDATE payments SET status=CASE WHEN method='test_card' THEN 'demo_refund_recorded' ELSE 'cancelled_by_host' END WHERE booking_id IN (SELECT id FROM bookings WHERE event_id=? AND status='cancelled_by_host')",(event_id,))
                    db.commit()
            except sqlite3.Error:
                return self.json_response({'error':'Could not cancel the workshop'},500)
            return self.json_response({'ok':True,'status':'cancelled','message':'Workshop cancelled. Demo payment statuses updated; no real refunds were processed.'})
        return self.json_response({'error':'Not found'},404)
    def do_PUT(self):
        if urlparse(self.path).path != '/api/me': return self.json_response({'error':'Not found'},404)
        user = self.require_user()
        if user is None: return
        try: data = self.read_json()
        except (ValueError,json.JSONDecodeError): return self.json_response({'error':'Invalid request data'},400)
        name = str(data.get('name','')).strip()[:100]
        city = str(data.get('city','')).strip()[:100]
        about = str(data.get('about','')).strip()[:500]
        if not name: return self.json_response({'error':'Name is required'},400)
        with connect() as db:
            db.execute('UPDATE users SET name=?,city=?,about=? WHERE id=?',(name,city,about,user['id']))
            row = db.execute('SELECT * FROM users WHERE id=?',(user['id'],)).fetchone()
        return self.json_response({'user':safe_user(row)})


def main():
    logging.basicConfig(level=logging.INFO,format='%(asctime)s %(levelname)s %(message)s')
    initialize_database()
    server = ThreadingHTTPServer((HOST,PORT),GatherHandler)
    print(f'Gather app and SQLite API: http://{HOST}:{PORT}')
    print(f'Database file: {DATABASE}')
    try: server.serve_forever()
    except KeyboardInterrupt: print('Stopping Gather server')
    finally: server.server_close()

if __name__ == '__main__':
    main()
