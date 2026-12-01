import csv
import io
import logging
import os
import re
from contextlib import asynccontextmanager
from datetime import datetime, timedelta

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, or_, text
from sqlalchemy.orm import Session
from starlette.middleware.sessions import SessionMiddleware

import storage
from config import settings
from db import Base, SessionLocal, engine, get_db
from models import Attachment, Comment, Ticket, TicketMeta, User, hash_password, verify_password

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s %(message)s')
log = logging.getLogger('ticketdesk')

STATUSES = ['Open', 'In Progress', 'Resolved', 'Closed']
ACTIVE = ['Open', 'In Progress']
NEXT_STATUS = {'Open': 'In Progress', 'In Progress': 'Resolved', 'Resolved': 'Closed'}
PRIORITIES = ['Low', 'Medium', 'High']
CATEGORIES = ['General', 'Hardware', 'Software', 'Network', 'Access', 'Email']
SLA_HOURS = {'High': 4, 'Medium': 24, 'Low': 72}  # target time to resolve, by priority
MAX_COMMENT = 2000
USERNAME_RE = re.compile(r'^[A-Za-z0-9._-]{3,50}$')
ROLES = ['requester', 'agent', 'admin']  # requester = employee who raises tickets
STOPWORDS = {'with', 'from', 'that', 'this', 'have', 'after', 'when', 'into', 'every', 'shows', 'keeps', 'cannot'}


@asynccontextmanager
async def lifespan(app: FastAPI):
    Base.metadata.create_all(bind=engine)  # creates tables if missing (also the new ones on RDS)
    with SessionLocal() as db:
        if settings.admin_password and not db.query(User).filter_by(username='admin').first():
            db.add(User(username='admin', password_hash=hash_password(settings.admin_password), role='admin'))
            db.commit()
            log.info('Seeded admin user')
    yield


app = FastAPI(title='TicketDesk', lifespan=lifespan)
app.add_middleware(SessionMiddleware, secret_key=settings.session_secret)
templates = Jinja2Templates(directory='templates')
app.mount('/static', StaticFiles(directory='static'), name='static')

if not settings.s3_bucket:  # local mode: serve uploaded files from disk
    os.makedirs('uploads', exist_ok=True)
    app.mount('/files', StaticFiles(directory='uploads'), name='files')


# ---------- helpers ----------

def sla(ticket: Ticket) -> dict:
    """Resolution target from priority. Active tickets count down; resolved ones show met or missed."""
    due = ticket.created_at + timedelta(hours=SLA_HOURS.get(ticket.priority, 24))
    if ticket.status not in ACTIVE:
        done = ticket.resolved_at or ticket.updated_at
        return {'state': 'met', 'label': 'SLA met'} if done <= due else {'state': 'missed', 'label': 'SLA missed'}
    left = due - datetime.utcnow()
    mins = int(abs(left.total_seconds()) // 60)
    span = f'{mins // 60}h {mins % 60}m' if mins >= 60 else f'{mins}m'
    if left.total_seconds() < 0:
        return {'state': 'breached', 'label': f'Overdue {span}'}
    total = SLA_HOURS.get(ticket.priority, 24) * 3600
    state = 'soon' if left.total_seconds() < total * 0.25 else 'ok'
    return {'state': state, 'label': f'Due in {span}'}


templates.env.globals['sla'] = sla


def current_user(request: Request, db: Session = Depends(get_db)) -> User:
    uid = request.session.get('user_id')
    user = db.get(User, uid) if uid else None
    if not user:
        raise HTTPException(status_code=303, headers={'Location': '/login'})
    return user


def get_ticket(db: Session, ticket_id: int) -> Ticket:
    ticket = db.get(Ticket, ticket_id)
    if not ticket:
        raise HTTPException(status_code=404, detail='Ticket not found')
    return ticket


def ensure_meta(db: Session, ticket: Ticket) -> TicketMeta:
    if not ticket.meta:
        ticket.meta = TicketMeta(ticket_id=ticket.id, category='General')
        db.flush()
    return ticket.meta


def touch(ticket: Ticket):
    ticket.updated_at = datetime.utcnow()


def save_attachment(db: Session, ticket: Ticket, file: UploadFile):
    data = file.file.read()
    if len(data) > settings.max_upload_mb * 1024 * 1024:
        raise HTTPException(status_code=400, detail='File larger than 5 MB')
    key = storage.save(ticket.id, file.filename, data, file.content_type)
    db.add(Attachment(ticket_id=ticket.id, filename=file.filename, storage_key=key))
    db.commit()
    log.info('Attachment %s saved for ticket %s', key, ticket.id)


def add_event(db: Session, ticket: Ticket, user: User, body: str):
    """Record an automatic activity entry (created, status changed, assigned, file attached)."""
    db.add(Comment(ticket_id=ticket.id, user_id=user.id, kind='event', body=body))


def filtered_tickets(db: Session, user: User, status=None, priority=None, category=None, q=None, mine=False):
    query = visible(db, user).outerjoin(TicketMeta).order_by(Ticket.created_at.desc())
    if status:
        query = query.filter(Ticket.status == status)
    if priority:
        query = query.filter(Ticket.priority == priority)
    if category:
        if category == 'General':
            query = query.filter(or_(TicketMeta.category == 'General', TicketMeta.ticket_id.is_(None)))
        else:
            query = query.filter(TicketMeta.category == category)
    if mine:
        query = query.filter(TicketMeta.assignee_id == user.id)
    if q:
        like = f'%{q}%'
        query = query.filter(or_(Ticket.title.ilike(like), Ticket.description.ilike(like)))
    return query.all()


def similar_tickets(db: Session, user: User, ticket: Ticket, limit: int = 3):
    words = [w for w in re.findall(r'[a-z0-9]{4,}', ticket.title.lower()) if w not in STOPWORDS][:5]
    if not words:
        return []
    cond = or_(*[Ticket.title.ilike(f'%{w}%') for w in words])
    return (visible(db, user).filter(cond, Ticket.id != ticket.id)
            .order_by(Ticket.created_at.desc()).limit(limit).all())


def require_admin(user: User):
    if user.role != 'admin':
        raise HTTPException(status_code=403, detail='Only an admin can do this')


def is_staff(user: User) -> bool:
    """Support agents and admins work on every ticket; requesters only see their own."""
    return user.role in ('agent', 'admin')


def require_staff(user: User):
    if not is_staff(user):
        raise HTTPException(status_code=403, detail='Only support agents and admins can do this')


def visible(db: Session, user: User):
    """Tickets this user may see."""
    query = db.query(Ticket)
    return query if is_staff(user) else query.filter(Ticket.created_by == user.id)


def get_visible_ticket(db: Session, user: User, ticket_id: int) -> Ticket:
    ticket = get_ticket(db, ticket_id)
    if not is_staff(user) and ticket.created_by != user.id:
        raise HTTPException(status_code=404, detail='Ticket not found')  # do not reveal other people's tickets
    return ticket


def validate_new_user(db: Session, username: str, password: str) -> str | None:
    if not USERNAME_RE.match(username):
        return 'Username must be 3-50 letters, numbers, dots, dashes or underscores'
    if len(password) < 8:
        return 'Password must be at least 8 characters'
    if db.query(User).filter_by(username=username).first():
        return 'That username already exists'
    return None


templates.env.globals['is_staff'] = is_staff


# ---------- auth ----------

@app.get('/health')
def health(db: Session = Depends(get_db)):
    db.execute(text('SELECT 1'))
    return {'status': 'ok', 'time': datetime.utcnow().isoformat()}


@app.get('/login')
def login_page(request: Request):
    return templates.TemplateResponse(request, 'login.html', {'error': None})


@app.post('/login')
def login(request: Request, username: str = Form(...), password: str = Form(...),
          db: Session = Depends(get_db)):
    user = db.query(User).filter_by(username=username).first()
    if not user or not verify_password(password, user.password_hash):
        log.warning('Failed login for %s', username)
        return templates.TemplateResponse(request, 'login.html',
                                          {'error': 'Invalid username or password'}, status_code=401)
    request.session['user_id'] = user.id
    log.info('User %s logged in', username)
    return RedirectResponse('/', status_code=303)


@app.get('/logout')
def logout(request: Request):
    request.session.clear()
    return RedirectResponse('/login', status_code=303)


@app.get('/signup')
def signup_page(request: Request):
    return templates.TemplateResponse(request, 'signup.html', {'error': None})


@app.post('/signup')
def signup(request: Request, username: str = Form(...), password: str = Form(...), confirm: str = Form(...),
           db: Session = Depends(get_db)):
    """Employees create their own account. New accounts are always requesters."""
    username = username.strip()
    error = 'Passwords do not match' if password != confirm else validate_new_user(db, username, password)
    if error:
        return templates.TemplateResponse(request, 'signup.html', {'error': error, 'username': username},
                                          status_code=400)
    user = User(username=username, password_hash=hash_password(password), role='requester')
    db.add(user)
    db.commit()
    request.session['user_id'] = user.id
    log.info('Requester %s signed up', username)
    return RedirectResponse('/', status_code=303)


# ---------- dashboard ----------

@app.get('/')
def dashboard(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    own = None if is_staff(user) else user.id  # requesters see figures for their own tickets only

    def scoped(query):
        return query.filter(Ticket.created_by == own) if own else query

    counts = dict(scoped(db.query(Ticket.status, func.count(Ticket.id))).group_by(Ticket.status).all())
    prio_counts = dict(scoped(db.query(Ticket.priority, func.count(Ticket.id)))
                       .filter(Ticket.status.in_(ACTIVE)).group_by(Ticket.priority).all())
    active = scoped(db.query(Ticket)).filter(Ticket.status.in_(ACTIVE)).all()
    breached = [t for t in active if sla(t)['state'] == 'breached']
    open_high = sum(1 for t in active if t.priority == 'High')
    if own:
        mine = len(active)  # requester: their own open tickets
    else:
        mine = db.query(func.count(TicketMeta.ticket_id)).select_from(TicketMeta).join(Ticket).filter(
            TicketMeta.assignee_id == user.id, Ticket.status.in_(ACTIVE)).scalar()
    avg_rating = scoped(db.query(func.avg(TicketMeta.rating)).select_from(TicketMeta).join(Ticket)).scalar()
    rated = scoped(db.query(func.count(TicketMeta.rating)).select_from(TicketMeta).join(Ticket)).scalar()
    recent = scoped(db.query(Ticket)).order_by(Ticket.created_at.desc()).limit(6).all()
    return templates.TemplateResponse(request, 'dashboard.html', {
        'user': user, 'counts': counts, 'total': sum(counts.values()), 'prio_counts': prio_counts,
        'priorities': PRIORITIES, 'statuses': STATUSES, 'breached': len(breached), 'open_high': open_high,
        'mine': mine, 'avg_rating': round(float(avg_rating), 1) if avg_rating else None, 'rated': rated,
        'recent': recent})


# ---------- tickets ----------

@app.get('/tickets')
def list_tickets(request: Request, status: str | None = None, priority: str | None = None,
                 category: str | None = None, q: str | None = None, mine: int = 0,
                 user: User = Depends(current_user), db: Session = Depends(get_db)):
    q = (q or '').strip()
    tickets = filtered_tickets(db, user, status, priority, category, q, bool(mine))
    return templates.TemplateResponse(request, 'tickets.html', {
        'user': user, 'tickets': tickets, 'status': status, 'priority': priority, 'category': category,
        'q': q, 'mine': mine, 'statuses': STATUSES, 'priorities': PRIORITIES, 'categories': CATEGORIES})


@app.get('/tickets/export.csv')
def export_tickets(status: str | None = None, priority: str | None = None, category: str | None = None,
                   q: str | None = None, mine: int = 0,
                   user: User = Depends(current_user), db: Session = Depends(get_db)):
    require_staff(user)

    def cell(value) -> str:
        value = '' if value is None else str(value)
        return "'" + value if value[:1] in ('=', '+', '-', '@') else value  # stop spreadsheet formulas

    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(['id', 'title', 'priority', 'status', 'category', 'assignee', 'raised_by', 'created_utc', 'sla'])
    for t in filtered_tickets(db, user, status, priority, category, (q or '').strip(), bool(mine)):
        writer.writerow([t.id, cell(t.title), t.priority, t.status, t.category,
                         t.assignee.username if t.assignee else '', t.creator.username,
                         t.created_at.strftime('%Y-%m-%d %H:%M'), sla(t)['label']])
    log.info('CSV export by %s', user.username)
    return Response(out.getvalue(), media_type='text/csv',
                    headers={'Content-Disposition': 'attachment; filename="tickets.csv"'})


@app.get('/tickets/new')
def new_ticket_page(request: Request, user: User = Depends(current_user)):
    return templates.TemplateResponse(request, 'new_ticket.html', {
        'user': user, 'priorities': PRIORITIES, 'categories': CATEGORIES, 'sla_hours': SLA_HOURS})


@app.post('/tickets')
def create_ticket(title: str = Form(...), description: str = Form(...), priority: str = Form('Medium'),
                  category: str = Form('General'), file: UploadFile | None = File(None),
                  user: User = Depends(current_user), db: Session = Depends(get_db)):
    if priority not in PRIORITIES:
        priority = 'Medium'
    if category not in CATEGORIES:
        category = 'General'
    ticket = Ticket(title=title.strip(), description=description.strip(), priority=priority, created_by=user.id)
    db.add(ticket)
    db.commit()
    db.refresh(ticket)
    db.add(TicketMeta(ticket_id=ticket.id, category=category))
    add_event(db, ticket, user, f'created the ticket ({category}, {priority} priority)')
    db.commit()
    log.info('Ticket %s created by %s', ticket.id, user.username)
    if file and file.filename:
        save_attachment(db, ticket, file)
        add_event(db, ticket, user, f'attached {file.filename}')
        db.commit()
    return RedirectResponse(f'/tickets/{ticket.id}', status_code=303)


@app.get('/tickets/{ticket_id}')
def ticket_detail(ticket_id: int, request: Request,
                  user: User = Depends(current_user), db: Session = Depends(get_db)):
    ticket = get_visible_ticket(db, user, ticket_id)
    files = [(a, storage.url(a.storage_key)) for a in ticket.attachments]
    return templates.TemplateResponse(request, 'ticket_detail.html', {
        'user': user, 't': ticket, 'files': files, 'statuses': STATUSES,
        'next_status': NEXT_STATUS.get(ticket.status),
        'users': db.query(User).filter(User.role.in_(['agent', 'admin'])).order_by(User.username).all(),
        'similar': similar_tickets(db, user, ticket), 'categories': CATEGORIES})


@app.post('/tickets/{ticket_id}/status')
def advance_status(ticket_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    require_staff(user)
    ticket = get_ticket(db, ticket_id)
    nxt = NEXT_STATUS.get(ticket.status)
    if not nxt:
        raise HTTPException(status_code=400, detail='Ticket is already closed')
    log.info('Ticket %s: %s -> %s by %s', ticket.id, ticket.status, nxt, user.username)
    add_event(db, ticket, user, f'changed status from {ticket.status} to {nxt}')
    if nxt == 'Resolved':
        ensure_meta(db, ticket).resolved_at = datetime.utcnow()
    ticket.status = nxt
    touch(ticket)
    db.commit()
    return RedirectResponse(f'/tickets/{ticket.id}', status_code=303)


@app.post('/tickets/{ticket_id}/reopen')
def reopen(ticket_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    ticket = get_visible_ticket(db, user, ticket_id)  # the requester can reopen their own ticket
    if ticket.status in ACTIVE:
        raise HTTPException(status_code=400, detail='Ticket is not resolved or closed')
    add_event(db, ticket, user, f'reopened the ticket (was {ticket.status})')
    meta = ensure_meta(db, ticket)
    meta.resolved_at = None
    meta.rating = None
    ticket.status = 'Open'
    touch(ticket)
    db.commit()
    log.info('Ticket %s reopened by %s', ticket.id, user.username)
    return RedirectResponse(f'/tickets/{ticket.id}', status_code=303)


@app.post('/tickets/{ticket_id}/assign')
def assign(ticket_id: int, assignee_id: str = Form(''), category: str = Form(''),
           user: User = Depends(current_user), db: Session = Depends(get_db)):
    require_staff(user)
    ticket = get_ticket(db, ticket_id)
    meta = ensure_meta(db, ticket)
    if category and category in CATEGORIES and category != meta.category:
        add_event(db, ticket, user, f'changed category from {meta.category} to {category}')
        meta.category = category
    new_id = int(assignee_id) if assignee_id.isdigit() else None
    if new_id != meta.assignee_id:
        target = db.get(User, new_id) if new_id else None
        if new_id and (not target or not is_staff(target)):
            raise HTTPException(status_code=400, detail='Tickets can only be assigned to agents or admins')
        meta.assignee_id = new_id
        add_event(db, ticket, user, f'assigned the ticket to {target.username}' if target else 'unassigned the ticket')
    touch(ticket)
    db.commit()
    return RedirectResponse(f'/tickets/{ticket.id}', status_code=303)


@app.post('/tickets/{ticket_id}/rate')
def rate(ticket_id: int, rating: int = Form(...), user: User = Depends(current_user), db: Session = Depends(get_db)):
    ticket = get_visible_ticket(db, user, ticket_id)
    if ticket.created_by != user.id:
        raise HTTPException(status_code=403, detail='Only the person who raised the ticket can rate it')
    if ticket.status in ACTIVE:
        raise HTTPException(status_code=400, detail='Only a resolved or closed ticket can be rated')
    if not 1 <= rating <= 5:
        raise HTTPException(status_code=400, detail='Rating must be 1 to 5')
    ensure_meta(db, ticket).rating = rating
    add_event(db, ticket, user, f'rated the support {rating}/5')
    db.commit()
    return RedirectResponse(f'/tickets/{ticket.id}', status_code=303)


@app.post('/tickets/{ticket_id}/attachments')
def add_attachment(ticket_id: int, file: UploadFile = File(...),
                   user: User = Depends(current_user), db: Session = Depends(get_db)):
    ticket = get_visible_ticket(db, user, ticket_id)
    save_attachment(db, ticket, file)
    add_event(db, ticket, user, f'attached {file.filename}')
    touch(ticket)
    db.commit()
    return RedirectResponse(f'/tickets/{ticket_id}', status_code=303)


@app.post('/tickets/{ticket_id}/comments')
def add_comment(ticket_id: int, body: str = Form(...),
                user: User = Depends(current_user), db: Session = Depends(get_db)):
    ticket = get_visible_ticket(db, user, ticket_id)
    body = body.strip()
    if not body:
        raise HTTPException(status_code=400, detail='Comment is empty')
    if len(body) > MAX_COMMENT:
        raise HTTPException(status_code=400, detail=f'Comment longer than {MAX_COMMENT} characters')
    db.add(Comment(ticket_id=ticket.id, user_id=user.id, kind='comment', body=body))
    touch(ticket)
    db.commit()
    log.info('Comment added to ticket %s by %s', ticket.id, user.username)
    return RedirectResponse(f'/tickets/{ticket.id}#activity', status_code=303)


# ---------- team ----------

@app.get('/team')
def team(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    require_staff(user)
    users = db.query(User).order_by(User.username).all()
    load = dict(db.query(TicketMeta.assignee_id, func.count(TicketMeta.ticket_id)).select_from(TicketMeta).join(Ticket)
                .filter(Ticket.status.in_(ACTIVE)).group_by(TicketMeta.assignee_id).all())
    return templates.TemplateResponse(request, 'team.html',
                                      {'user': user, 'users': users, 'load': load, 'error': None})


@app.post('/team')
def add_member(request: Request, username: str = Form(...), password: str = Form(...), role: str = Form('agent'),
               user: User = Depends(current_user), db: Session = Depends(get_db)):
    require_admin(user)
    username = username.strip()
    error = validate_new_user(db, username, password)
    if error:
        users = db.query(User).order_by(User.username).all()
        return templates.TemplateResponse(request, 'team.html',
                                          {'user': user, 'users': users, 'load': {}, 'error': error},
                                          status_code=400)
    db.add(User(username=username, password_hash=hash_password(password),
                role=role if role in ROLES else 'agent'))
    db.commit()
    log.info('User %s added by %s', username, user.username)
    return RedirectResponse('/team', status_code=303)
