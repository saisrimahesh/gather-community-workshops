import importlib.util
import json
import sys
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

SOURCE = Path(r'C:\Users\ADMIN\AppData\Local\Gather\app\server.py')
spec = importlib.util.spec_from_file_location('gather_test_server', SOURCE)
app = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = app
spec.loader.exec_module(app)

@pytest.fixture
def api(tmp_path):
    app.DATABASE = tmp_path / 'test.sqlite'
    app._LOGIN_ATTEMPTS.clear()
    app.initialize_database()
    server = ThreadingHTTPServer(('127.0.0.1', 0), app.GatherHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f'http://127.0.0.1:{server.server_port}'
    server.shutdown(); server.server_close(); thread.join(timeout=2)

def call(base, method, path, data=None, cookie=None):
    parsed = __import__('urllib.parse', fromlist=['urlsplit']).urlsplit(base)
    conn = HTTPConnection(parsed.hostname, parsed.port, timeout=15)
    body = json.dumps(data).encode() if data is not None else None
    headers = {'Content-Type':'application/json'}
    if cookie: headers['Cookie'] = cookie
    conn.request(method, path, body=body, headers=headers)
    response=conn.getresponse(); payload=response.read(); status=response.status
    set_cookie=response.getheader('Set-Cookie'); conn.close()
    return status, json.loads(payload) if payload else {}, set_cookie

def register(base, role='attendee'):
    email=f'{uuid.uuid4().hex}@qa.invalid'
    status, body, cookie=call(base,'POST','/api/register',{'name':'Test User','email':email,'password':'QaPassphrase_2026!','role':role})
    assert status == 201, body
    return body['user'], cookie

def add_event(event_id=None, *, starts=None, cancelled=None, available=2, capacity=None, host_id=None):
    event_id=event_id or uuid.uuid4().hex
    now=datetime.now(timezone.utc)
    starts=starts or (now+timedelta(days=3)).isoformat()
    capacity=capacity or available
    with app.connect() as db:
        db.execute('''INSERT INTO events(id,name,category,starts_at,location,price_cents,capacity,available,photo,status,host_id,created_at,cancelled_at)
        VALUES(?,?,?,?,?,?,?,?,?,'approved',?,?,?)''',(event_id,'QA event','Art',starts,'QA location',100,capacity,available,'photo',host_id,now.isoformat(),cancelled))
    return event_id

def booking(base,cookie,event_id,seats=1):
    return call(base,'POST','/api/bookings',{'event_id':event_id,'seats':seats,'payment_method':'cash_at_event'},cookie)

def test_health_and_json_errors(api):
    assert call(api,'GET','/api/health')[0:2] == (200,{'ok':True,'database':'sqlite'})
    status, body, _=call(api,'GET','/api/host/events')
    assert status==401 and set(body['error'])=={'code','message'}

def test_event_visibility_past_and_cancelled_hidden(api):
    add_event('past',starts=(datetime.now(timezone.utc)-timedelta(days=1)).isoformat())
    add_event('cancelled',cancelled=datetime.now(timezone.utc).isoformat())
    active=add_event('upcoming')
    status, body, _=call(api,'GET','/api/events')
    assert status==200
    ids={event['id'] for event in body['events']}
    assert active in ids and 'past' not in ids and 'cancelled' not in ids

@pytest.mark.parametrize('kind', ['past','cancelled'])
def test_booking_rejects_past_or_cancelled(api,kind):
    _,cookie=register(api)
    kwargs={'starts':(datetime.now(timezone.utc)-timedelta(days=1)).isoformat()} if kind=='past' else {'cancelled':datetime.now(timezone.utc).isoformat()}
    event=add_event(**kwargs)
    status,body,_=booking(api,cookie,event)
    assert status==404 and 'message' in body['error']

def test_last_seat_race_returns_one_201_and_one_409(api):
    _,cookie1=register(api); _,cookie2=register(api)
    event=add_event(available=1,capacity=1)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results=list(pool.map(lambda c: booking(api,c,event),[cookie1,cookie2]))
    assert sorted(result[0] for result in results)==[201,409]

def test_role_authorization_401_and_403(api):
    assert call(api,'GET','/api/host/events')[0]==401
    _,guest=register(api)
    status,body,_=call(api,'GET','/api/host/events',cookie=guest)
    assert status==403 and body['error']['code']=='HTTP_403'

def test_duplicate_active_booking_rejected_409(api):
    _,cookie=register(api); event=add_event(available=3,capacity=3)
    assert booking(api,cookie,event)[0]==201
    status,body,_=booking(api,cookie,event)
    assert status==409 and 'active booking' in body['error']['message'].lower()
    with app.connect() as db: assert db.execute('SELECT available FROM events WHERE id=?',(event,)).fetchone()[0]==2

def test_cancellation_24h_window_and_transactional_seat_restore(api):
    _,cookie=register(api)
    event=add_event(available=2,capacity=2,starts=(datetime.now(timezone.utc)+timedelta(hours=48)).isoformat())
    status,created,_=booking(api,cookie,event); assert status==201
    booking_id=created['booking_id']
    status,body,_=call(api,'DELETE',f'/api/bookings/{booking_id}',cookie=cookie)
    assert status==200
    with app.connect() as db:
        assert db.execute('SELECT available FROM events WHERE id=?',(event,)).fetchone()[0]==2
        assert db.execute('SELECT status FROM bookings WHERE id=?',(booking_id,)).fetchone()[0]=='cancelled_by_guest'
    close=add_event(available=2,capacity=2,starts=(datetime.now(timezone.utc)+timedelta(hours=12)).isoformat())
    _,created,_=booking(api,cookie,close)
    status,body,_=call(api,'DELETE',f"/api/bookings/{created['booking_id']}",cookie=cookie)
    assert status==409 and '24 hours' in body['error']['message']
    with app.connect() as db: assert db.execute('SELECT available FROM events WHERE id=?',(close,)).fetchone()[0]==1

def test_checkin_is_idempotent(api):
    host,host_cookie=register(api,'organizer'); guest_cookie=register(api)[1]
    event=add_event(available=2,capacity=2,host_id=host['id'])
    status,created,_=booking(api,guest_cookie,event); assert status==201
    path=f"/api/host/bookings/{created['booking_id']}/checkin"
    assert call(api,'POST',path,{},host_cookie)[1]['status']=='checked_in'
    status,body,_=call(api,'POST',path,{},host_cookie)
    assert status==200 and body['status']=='already_checked_in'

def test_login_rate_limited(api):
    for _ in range(app.LOGIN_LIMIT):
        status,body,_=call(api,'POST','/api/login',{'email':'nobody@qa.invalid','password':'bad'})
        assert status==401 and isinstance(body['error'],dict)
    status,body,_=call(api,'POST','/api/login',{'email':'nobody@qa.invalid','password':'bad'})
    assert status==429 and body['error']['code']=='HTTP_429'
