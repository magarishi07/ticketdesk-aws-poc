"""Unit tests: run the app against a temporary SQLite file (no AWS, no PostgreSQL).

Run from the app folder:  cd app && python -m pytest ../tests/unit -v
"""
import os

os.environ['DATABASE_URL'] = 'sqlite:///./test.db'
os.environ['SESSION_SECRET'] = 'test-only-secret'
os.environ['ADMIN_PASSWORD'] = 'test-only-pass'
os.environ.pop('S3_BUCKET', None)
os.environ.pop('APP_SECRET_NAME', None)

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import main  # noqa: E402


@pytest.fixture
def client():
    with TestClient(main.app) as c:
        yield c


@pytest.fixture
def logged_in(client):
    r = client.post('/login', data={'username': 'admin', 'password': 'test-only-pass'}, follow_redirects=False)
    assert r.status_code == 303
    return client


def test_health(client):
    assert client.get('/health').json()['status'] == 'ok'


def test_login_required(client):
    r = client.get('/tickets', follow_redirects=False)
    assert r.status_code == 303


def test_wrong_password(client):
    r = client.post('/login', data={'username': 'admin', 'password': 'nope'})
    assert r.status_code == 401


def test_ticket_lifecycle(logged_in):
    r = logged_in.post('/tickets', data={'title': 'Printer jam', 'description': 'Floor 3', 'priority': 'Low'},
                       files={'file': ('notes.txt', b'paper stuck', 'text/plain')}, follow_redirects=False)
    assert r.status_code == 303
    path = r.headers['location']
    assert 'notes.txt' in logged_in.get(path).text
    for status in ['In Progress', 'Resolved', 'Closed']:
        logged_in.post(f'{path}/status')
        assert f'<b>Status:</b> {status}' in logged_in.get(path).text
    assert logged_in.post(f'{path}/status', follow_redirects=False).status_code == 400


# ---------- new features ----------
import uuid  # noqa: E402
from datetime import datetime, timedelta  # noqa: E402
from types import SimpleNamespace  # noqa: E402


def new_ticket(c, title, priority='Medium', category='General'):
    r = c.post('/tickets', data={'title': title, 'description': 'details', 'priority': priority,
                                 'category': category}, follow_redirects=False)
    assert r.status_code == 303
    return r.headers['location']


def test_search_and_filters(logged_in):
    tag = uuid.uuid4().hex[:8]
    new_ticket(logged_in, f'Wifi drops {tag}', 'High', 'Network')
    new_ticket(logged_in, f'Mouse broken {tag}', 'Low', 'Hardware')
    page = logged_in.get('/tickets', params={'q': f'wifi drops {tag}'}).text
    assert f'Wifi drops {tag}' in page and f'Mouse broken {tag}' not in page
    page = logged_in.get('/tickets', params={'q': tag, 'category': 'Hardware'}).text
    assert f'Mouse broken {tag}' in page and f'Wifi drops {tag}' not in page
    page = logged_in.get('/tickets', params={'q': tag, 'priority': 'High'}).text
    assert f'Wifi drops {tag}' in page and f'Mouse broken {tag}' not in page


def test_comment_and_activity(logged_in):
    path = new_ticket(logged_in, 'Screen flicker')
    r = logged_in.post(f'{path}/comments', data={'body': 'Tried a new cable'}, follow_redirects=False)
    assert r.status_code == 303
    page = logged_in.get(path).text
    assert 'Tried a new cable' in page and 'created the ticket' in page
    assert logged_in.post(f'{path}/comments', data={'body': '   '}).status_code == 400


def test_assign_and_mine(logged_in):
    tag = uuid.uuid4().hex[:8]
    path = new_ticket(logged_in, f'Assign me {tag}')
    with main.SessionLocal() as db:
        admin_id = db.query(main.User).filter_by(username='admin').one().id
    logged_in.post(f'{path}/assign', data={'assignee_id': str(admin_id), 'category': 'Software'})
    page = logged_in.get(path).text
    assert 'assigned the ticket to admin' in page and 'changed category from General to Software' in page
    assert f'Assign me {tag}' in logged_in.get('/tickets', params={'mine': 1, 'q': tag}).text


def test_resolve_rate_reopen(logged_in):
    path = new_ticket(logged_in, 'Rate me')
    assert logged_in.post(f'{path}/rate', data={'rating': 5}).status_code == 400  # still open
    logged_in.post(f'{path}/status')
    logged_in.post(f'{path}/status')  # now Resolved
    assert 'How was the support?' in logged_in.get(path).text
    assert logged_in.post(f'{path}/rate', data={'rating': 9}).status_code == 400
    logged_in.post(f'{path}/rate', data={'rating': 4})
    assert 'rated the support 4/5' in logged_in.get(path).text
    logged_in.post(f'{path}/reopen')
    page = logged_in.get(path).text
    assert '<b>Status:</b> Open' in page and 'reopened the ticket' in page
    assert logged_in.post(f'{path}/reopen').status_code == 400  # already open


def test_csv_export_blocks_formulas(logged_in):
    tag = uuid.uuid4().hex[:8]
    new_ticket(logged_in, f'=HYPERLINK("x") {tag}')
    r = logged_in.get('/tickets/export.csv', params={'q': tag})
    assert r.status_code == 200 and r.headers['content-type'].startswith('text/csv')
    lines = r.text.splitlines()
    assert lines[0].startswith('id,title,priority')
    assert "'=HYPERLINK" in r.text


def test_team_admin_only(logged_in):
    name = 'agent' + uuid.uuid4().hex[:6]
    r = logged_in.post('/team', data={'username': name, 'password': 'longenough1', 'role': 'agent'},
                       follow_redirects=False)
    assert r.status_code == 303 and name in logged_in.get('/team').text
    assert logged_in.post('/team', data={'username': name, 'password': 'longenough1'}).status_code == 400
    with TestClient(main.app) as agent:
        agent.post('/login', data={'username': name, 'password': 'longenough1'})
        r = agent.post('/team', data={'username': name + 'x', 'password': 'longenough1'})
        assert r.status_code == 403


def test_sla_states():
    now = datetime.utcnow()
    t = SimpleNamespace(priority='High', status='Open', created_at=now - timedelta(hours=5),
                        resolved_at=None, updated_at=now)
    assert main.sla(t)['state'] == 'breached'
    t.created_at = now - timedelta(minutes=30)
    assert main.sla(t)['state'] == 'ok'
    t.status, t.resolved_at = 'Resolved', t.created_at + timedelta(hours=1)
    assert main.sla(t)['state'] == 'met'


def test_dashboard_widgets(logged_in):
    page = logged_in.get('/').text
    assert 'SLA breached' in page and 'Status mix' in page and 'Active by priority' in page


# ---------- roles: requester, agent, admin ----------

def signup(name):
    c = TestClient(main.app)
    c.__enter__()
    r = c.post('/signup', data={'username': name, 'password': 'requester1', 'confirm': 'requester1'},
               follow_redirects=False)
    assert r.status_code == 303
    return c


def test_signup_creates_requester():
    name = 'emp' + uuid.uuid4().hex[:6]
    c = signup(name)
    page = c.get('/').text
    assert 'My tickets' in page and 'Requester' in page and 'href="/team"' not in page
    with main.SessionLocal() as db:
        assert db.query(main.User).filter_by(username=name).one().role == 'requester'
    bad = TestClient(main.app).post('/signup', data={'username': 'x' + name, 'password': 'requester1',
                                                     'confirm': 'different1'})
    assert bad.status_code == 400 and 'Passwords do not match' in bad.text


def test_requester_sees_only_own_tickets(logged_in):
    tag = uuid.uuid4().hex[:8]
    admin_path = new_ticket(logged_in, f'Admin only {tag}')
    emp = signup('emp' + uuid.uuid4().hex[:6])
    own_path = new_ticket(emp, f'My laptop {tag}')
    page = emp.get('/tickets', params={'q': tag}).text
    assert f'My laptop {tag}' in page and f'Admin only {tag}' not in page
    assert emp.get(admin_path).status_code == 404
    assert emp.post(f'{admin_path}/comments', data={'body': 'hi'}).status_code == 404
    assert f'My laptop {tag}' in logged_in.get('/tickets', params={'q': tag}).text  # staff see everything
    assert emp.post(f'{own_path}/comments', data={'body': 'Any update?'}, follow_redirects=False).status_code == 303


def test_requester_cannot_do_staff_actions(logged_in):
    emp = signup('emp' + uuid.uuid4().hex[:6])
    path = new_ticket(emp, 'Printer offline')
    assert emp.post(f'{path}/status').status_code == 403
    assert emp.post(f'{path}/assign', data={'assignee_id': ''}).status_code == 403
    assert emp.get('/tickets/export.csv').status_code == 403
    assert emp.get('/team').status_code == 403
    assert emp.post('/team', data={'username': 'sneaky' + uuid.uuid4().hex[:4], 'password': 'longenough1'}
                    ).status_code == 403


def test_requester_rates_and_reopens_own_ticket(logged_in):
    emp = signup('emp' + uuid.uuid4().hex[:6])
    path = new_ticket(emp, 'Monitor flicker')
    logged_in.post(f'{path}/status')
    logged_in.post(f'{path}/status')  # support resolves it
    assert logged_in.post(f'{path}/rate', data={'rating': 5}).status_code == 403  # only the requester rates
    emp.post(f'{path}/rate', data={'rating': 5})
    assert 'rated the support 5/5' in emp.get(path).text
    emp.post(f'{path}/reopen')
    assert '<b>Status:</b> Open' in emp.get(path).text


def test_cannot_assign_to_requester(logged_in):
    name = 'emp' + uuid.uuid4().hex[:6]
    signup(name)
    path = new_ticket(logged_in, 'Assign check')
    with main.SessionLocal() as db:
        emp_id = db.query(main.User).filter_by(username=name).one().id
    assert logged_in.post(f'{path}/assign', data={'assignee_id': str(emp_id)}).status_code == 400
