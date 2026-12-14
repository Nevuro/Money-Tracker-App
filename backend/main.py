import os
import secrets
import uuid
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Optional, List
from enum import Enum

from fastapi import FastAPI, Depends, HTTPException, status, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer, OAuth2PasswordRequestForm
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse
from jose import JWTError, jwt
from passlib.context import CryptContext
from pydantic import BaseModel, Field, ConfigDict, field_serializer
from sqlalchemy import create_engine, Column, String, Float, DateTime, ForeignKey, Boolean, Integer, Text, func, extract
from sqlalchemy.orm import sessionmaker, Session, relationship, declarative_base

# --- Config -----------------------------------------------------------------
# Paths resolve from this file, never from the working directory: starting
# uvicorn anywhere but backend/ used to create a second, empty database.
BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR.parent / "database"
DATA_DIR.mkdir(parents=True, exist_ok=True)

DATABASE_URL = os.environ.get("MONEY_TRACKER_DATABASE_URL") or (
    "sqlite:///" + (DATA_DIR / "money_tracker.db").as_posix()
)

# Set both to create the first account unattended. If neither is set, the first
# run prints a setup token and POST /setup creates the account from the browser.
BOOTSTRAP_USERNAME = os.environ.get("MONEY_TRACKER_USERNAME", "").strip()
BOOTSTRAP_PASSWORD = os.environ.get("MONEY_TRACKER_PASSWORD", "")


def _flag(name: str, default: bool = False) -> bool:
    return os.environ.get(name, str(default)).strip().lower() in ("1", "true", "yes", "on")


# Local by default: this is one person's money, and the reloader must never be
# reachable from the network. Set MONEY_TRACKER_HOST=0.0.0.0 to open it to the LAN.
HOST = os.environ.get("MONEY_TRACKER_HOST", "127.0.0.1")
PORT = int(os.environ.get("MONEY_TRACKER_PORT", "8000"))
DEBUG = _flag("MONEY_TRACKER_DEBUG")
RELOAD = _flag("MONEY_TRACKER_RELOAD")
TOKEN_TTL_MINUTES = int(os.environ.get("MONEY_TRACKER_TOKEN_MINUTES", str(60 * 24 * 7)))
CORS_ORIGINS = [o.strip() for o in os.environ.get("MONEY_TRACKER_CORS_ORIGINS", "").split(",") if o.strip()]


def _jwt_secret() -> str:
    """The token signing key: from the environment, or generated once and kept.

    A new key on every start would sign every device out on each restart; a key
    in the source would let anyone with the repo mint a token.
    """
    configured = os.environ.get("MONEY_TRACKER_SECRET")
    if configured:
        return configured
    path = DATA_DIR / "jwt_secret"
    try:
        existing = path.read_text(encoding="utf-8").strip()
    except OSError:
        existing = ""
    if len(existing) >= 32:
        return existing
    value = secrets.token_hex(32)
    try:
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(value + "\n")
        os.chmod(path, 0o600)
    except OSError:
        pass
    return value


JWT_SECRET = _jwt_secret()
JWT_ALGORITHM = "HS256"

# Database
engine = create_engine(DATABASE_URL, connect_args={"check_same_thread": False})
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()

# Rows written before accounts existed belong to this id; the first account
# adopts them so no data is orphaned.
LEGACY_USER_ID = "default_user"

PIASTRES = Decimal("100")

def to_piastres(value) -> int:
    """Whole piastres, rounded half up once."""
    return int((Decimal(str(value)) * PIASTRES).quantize(Decimal("1")))


def from_piastres(piastres) -> Decimal:
    return (Decimal(int(piastres or 0)) / PIASTRES).quantize(Decimal("0.01"))


def to_json_amount(piastres) -> float:
    """The number the browser receives: 123.45, not "123.45".

    The value is computed as an exact integer and only rendered as a float, so
    nothing downstream can drift by a piastre.
    """
    return float(from_piastres(piastres))

class TransactionTypeEnum(str, Enum):
    INCOME = "income"
    EXPENSE = "expense"

class AccountTypeEnum(str, Enum):
    WALLET = "wallet"
    INSTAPAY = "instapay"
    VISA = "visa"

class User(Base):
    __tablename__ = "users"
    id = Column(String(36), primary_key=True, index=True)
    username = Column(String(64), unique=True, nullable=True, index=True)
    password_hash = Column(String(255), nullable=True)
    is_active = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime, default=datetime.utcnow)

    def set_password(self, raw: str) -> None:
        self.password_hash = pwd_context.hash(raw)

    def check_password(self, raw: str) -> bool:
        if not self.password_hash:
            return False
        return pwd_context.verify(raw, self.password_hash)


class Transaction(Base):
    __tablename__ = "transactions"
    id = Column(String(36), primary_key=True, index=True)
    user_id = Column(String(36), nullable=False, index=True)
    type = Column(String(20), nullable=False)
    account = Column(String(20), nullable=False)
    # Money is whole piastres (1 EGP = 100). The API still speaks pounds.
    amount_c = Column(Integer, nullable=False)
    category = Column(String(100), nullable=False)
    date = Column(DateTime, nullable=False, index=True)
    note = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    @property
    def amount(self) -> Decimal:
        return from_piastres(self.amount_c)


class Category(Base):
    __tablename__ = "categories"
    id = Column(String(36), primary_key=True, index=True)
    user_id = Column(String(36), nullable=False, index=True)
    name = Column(String(100), nullable=False)
    type = Column(String(20), nullable=False)
    color = Column(String(7), nullable=False)
    is_default = Column(Boolean, default=False)
    created_at = Column(DateTime, default=datetime.utcnow)

class Budget(Base):
    __tablename__ = "budgets"
    id = Column(String(36), primary_key=True, index=True)
    user_id = Column(String(36), nullable=False, index=True)
    category_id = Column(String(36), ForeignKey("categories.id"), nullable=False)
    amount_c = Column(Integer, nullable=False)
    period = Column(String(20), default="monthly")
    start_date = Column(DateTime, nullable=False)
    end_date = Column(DateTime, nullable=True)
    alert_threshold = Column(Integer, default=80)
    created_at = Column(DateTime, default=datetime.utcnow)

    @property
    def amount(self) -> Decimal:
        return from_piastres(self.amount_c)


Base.metadata.create_all(bind=engine)

# Schema versioning: see backend/migrations.py. An existing database is
# converted in place (money to piastres, users gain login columns) before any
# request is served.
from migrations import migrate  # noqa: E402

migrate(engine)


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

# Pydantic schemas
class UserRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    username: Optional[str] = None

class Token(BaseModel):
    access_token: str
    token_type: str = "bearer"
    username: str

class AuthStatus(BaseModel):
    needs_setup: bool
    authenticated: bool = False
    username: Optional[str] = None

class Credentials(BaseModel):
    username: str = Field(min_length=3, max_length=64, pattern=r"^[A-Za-z0-9._-]+$")
    password: str = Field(min_length=8, max_length=200)

class SetupRequest(Credentials):
    """The one-time first-run form: the token printed at startup plus the account."""

    setup_token: str = Field(min_length=8)

class TransactionCreate(BaseModel):
    type: str
    account: str
    amount: Decimal = Field(gt=0, max_digits=12, decimal_places=2)
    category: str
    date: datetime
    note: Optional[str] = None

    @field_serializer("amount")
    def _amount_as_number(self, value: Decimal) -> float:
        return float(value)

class TransactionRead(TransactionCreate):
    model_config = ConfigDict(from_attributes=True)
    id: str
    user_id: str
    created_at: datetime
    updated_at: datetime

class TransactionUpdate(BaseModel):
    type: Optional[str] = None
    account: Optional[str] = None
    amount: Optional[Decimal] = Field(default=None, gt=0, max_digits=12, decimal_places=2)
    category: Optional[str] = None
    date: Optional[datetime] = None
    note: Optional[str] = None

    @field_serializer("amount")
    def _amount_as_number(self, value: Optional[Decimal]) -> Optional[float]:
        return None if value is None else float(value)

class CategoryCreate(BaseModel):
    name: str
    type: str
    color: str = Field(pattern=r"^#[0-9A-Fa-f]{6}$")

class CategoryRead(CategoryCreate):
    model_config = ConfigDict(from_attributes=True)
    id: str
    user_id: str
    is_default: bool

class CategoryUpdate(BaseModel):
    name: Optional[str] = None
    type: Optional[str] = None
    color: Optional[str] = Field(default=None, pattern=r"^#[0-9A-Fa-f]{6}$")

class BudgetCreate(BaseModel):
    category_id: str
    amount: Decimal = Field(gt=0, max_digits=12, decimal_places=2)
    period: str = "monthly"
    start_date: datetime
    end_date: Optional[datetime] = None
    alert_threshold: int = Field(default=80, ge=10, le=100)

    @field_serializer("amount")
    def _amount_as_number(self, value: Decimal) -> float:
        return float(value)

class BudgetRead(BudgetCreate):
    model_config = ConfigDict(from_attributes=True)
    id: str
    user_id: str

class BudgetUpdate(BaseModel):
    category_id: Optional[str] = None
    amount: Optional[Decimal] = Field(default=None, gt=0, max_digits=12, decimal_places=2)
    period: Optional[str] = None
    start_date: Optional[datetime] = None
    end_date: Optional[datetime] = None
    alert_threshold: Optional[int] = Field(default=None, ge=10, le=100)

    @field_serializer("amount")
    def _amount_as_number(self, value: Optional[Decimal]) -> Optional[float]:
        return None if value is None else float(value)

class StatsResponse(BaseModel):
    totals: dict
    expense_by_category: dict

# App
app = FastAPI(title="Money Tracker API")

# The SPA is served by this same app, so no cross-origin request is needed by
# default. Set MONEY_TRACKER_CORS_ORIGINS only to run the frontend elsewhere.
if CORS_ORIGINS:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=CORS_ORIGINS,
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )

# --- Authentication ----------------------------------------------------------
# One account per installation. A bcrypt hash on the user row, a JWT bearer
# token in the browser, and every data route behind get_current_user.
pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")
bearer_scheme = HTTPBearer(auto_error=False)
SETUP_TOKEN_FILE = DATA_DIR / ".setup_token"


def create_access_token(user: User) -> str:
    payload = {
        "sub": user.id,
        "username": user.username,
        "exp": datetime.utcnow() + timedelta(minutes=TOKEN_TTL_MINUTES),
    }
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGORITHM)


def _unauthorized(detail: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=detail,
        headers={"WWW-Authenticate": "Bearer"},
    )


def get_current_user(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(bearer_scheme),
    db: Session = Depends(get_db),
) -> User:
    if credentials is None:
        raise _unauthorized("Not authenticated")
    try:
        payload = jwt.decode(credentials.credentials, JWT_SECRET, algorithms=[JWT_ALGORITHM])
    except JWTError:
        raise _unauthorized("Could not validate credentials")
    user = db.get(User, payload.get("sub"))
    if user is None or not user.is_active:
        raise _unauthorized("Could not validate credentials")
    return user


def account_count(db: Session) -> int:
    return db.query(User).filter(User.username.isnot(None)).count()


def read_setup_token() -> Optional[str]:
    try:
        value = SETUP_TOKEN_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return value or None


def _adopt_legacy_rows(db: Session, user_id: str) -> None:
    """Rows written before accounts existed move to the first account."""
    for model in (Transaction, Category, Budget):
        db.query(model).filter(model.user_id == LEGACY_USER_ID).update({"user_id": user_id})
    db.commit()


def ensure_first_run_account() -> None:
    """Create the account from the environment, or arm a one-time setup token.

    MONEY_TRACKER_USERNAME + MONEY_TRACKER_PASSWORD win: the account exists
    before the first request, with no browser step. Otherwise a token is printed
    and written to database/.setup_token (mode 0600), and POST /setup creates
    the account with it once.
    """
    db = SessionLocal()
    try:
        if account_count(db):
            return
        if BOOTSTRAP_USERNAME and BOOTSTRAP_PASSWORD:
            if len(BOOTSTRAP_PASSWORD) < 8:
                print("[auth] MONEY_TRACKER_PASSWORD must be at least 8 characters; no account created.")
                return
            user = User(id=str(uuid.uuid4()), username=BOOTSTRAP_USERNAME, is_active=True)
            user.set_password(BOOTSTRAP_PASSWORD)
            db.add(user)
            db.commit()
            _adopt_legacy_rows(db, user.id)
            print(f"[auth] created account '{BOOTSTRAP_USERNAME}' from the environment.")
            return
        if read_setup_token():
            return
        token = secrets.token_urlsafe(24)
        try:
            fd = os.open(str(SETUP_TOKEN_FILE), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(token + "\n")
            os.chmod(SETUP_TOKEN_FILE, 0o600)
        except OSError as exc:
            print(f"[auth] could not write {SETUP_TOKEN_FILE}: {exc}")
        print("=" * 64)
        print("No account exists yet. Open the app and use the setup form with this token:")
        print(f"    {token}")
        print(f"(also written to {SETUP_TOKEN_FILE})")
        print("=" * 64)
    finally:
        db.close()


@app.post("/token", response_model=Token)
def login(form: OAuth2PasswordRequestForm = Depends(), db: Session = Depends(get_db)):
    """OAuth2 password flow: the only way to get a token."""
    username = (form.username or "").strip()
    user = db.query(User).filter(func.lower(User.username) == username.lower()).first()
    if user is None or not user.is_active or not user.check_password(form.password):
        raise _unauthorized("Incorrect username or password")
    return Token(access_token=create_access_token(user), username=user.username)


@app.get("/auth/status", response_model=AuthStatus)
def auth_status(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(bearer_scheme),
    db: Session = Depends(get_db),
):
    """What the login screen needs before anyone is signed in."""
    username = None
    if credentials is not None:
        try:
            payload = jwt.decode(credentials.credentials, JWT_SECRET, algorithms=[JWT_ALGORITHM])
            user = db.get(User, payload.get("sub"))
            username = user.username if user else None
        except JWTError:
            username = None
    return AuthStatus(needs_setup=account_count(db) == 0, authenticated=username is not None, username=username)


@app.post("/setup", response_model=Token)
def setup(payload: SetupRequest, db: Session = Depends(get_db)):
    """First run only: create the account with the token printed at startup."""
    if account_count(db):
        raise HTTPException(status_code=409, detail="An account already exists; sign in instead.")
    expected = read_setup_token()
    if not expected:
        raise HTTPException(
            status_code=409,
            detail="Setup is closed. Start the server once to print a setup token, or set "
            "MONEY_TRACKER_USERNAME and MONEY_TRACKER_PASSWORD.",
        )
    if not secrets.compare_digest(payload.setup_token.strip(), expected):
        raise HTTPException(status_code=403, detail="That setup token is not right.")
    user = User(id=str(uuid.uuid4()), username=payload.username, is_active=True)
    user.set_password(payload.password)
    db.add(user)
    db.commit()
    db.refresh(user)
    _adopt_legacy_rows(db, user.id)
    try:
        SETUP_TOKEN_FILE.unlink()
    except OSError:
        pass
    return Token(access_token=create_access_token(user), username=user.username)


# First run: create the account from the environment, or arm the setup token.
# Called at import so a server loading `main:app` behaves like `python main.py`.
ensure_first_run_account()


# Default categories
DEFAULT_CATEGORIES = [
    {"name": "مرتب", "type": "income", "color": "#27ae60", "is_default": True},
    {"name": "عمل حر", "type": "income", "color": "#2ecc71", "is_default": True},
    {"name": "استثمار", "type": "income", "color": "#1abc9c", "is_default": True},
    {"name": "أكل", "type": "expense", "color": "#e74c3c", "is_default": True},
    {"name": "مواصلات", "type": "expense", "color": "#f39c12", "is_default": True},
    {"name": "تسوق", "type": "expense", "color": "#9b59b6", "is_default": True},
    {"name": "فواتير", "type": "expense", "color": "#e67e22", "is_default": True},
    {"name": "صحة", "type": "expense", "color": "#c0392b", "is_default": True},
    {"name": "تعليم", "type": "expense", "color": "#3498db", "is_default": True},
    {"name": "ترفيه", "type": "expense", "color": "#1abc9c", "is_default": True},
    {"name": "أخرى", "type": "expense", "color": "#7f8c8d", "is_default": False},
]

def ensure_default_categories(db: Session, user_id: str):
    count = db.query(Category).filter(Category.user_id == user_id).count()
    if count == 0:
        for cat in DEFAULT_CATEGORIES:
            db.add(Category(
                id=str(uuid.uuid4()),
                user_id=user_id,
                **cat
            ))
        db.commit()

# Transaction endpoints
@app.post("/api/transactions", response_model=TransactionRead, status_code=201)
def create_transaction(
    txn: TransactionCreate,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    ensure_default_categories(db, user.id)
    data = txn.model_dump()
    data["amount_c"] = to_piastres(data.pop("amount"))
    transaction = Transaction(
        id=str(uuid.uuid4()),
        user_id=user.id,
        **data
    )
    db.add(transaction)
    db.commit()
    db.refresh(transaction)
    return transaction

@app.get("/api/transactions", response_model=List[TransactionRead])
def list_transactions(
    month: Optional[str] = None,
    account: Optional[str] = None,
    category: Optional[str] = None,
    type: Optional[str] = None,
    skip: int = 0,
    limit: int = 100,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    query = db.query(Transaction).filter(Transaction.user_id == user.id)

    if month:
        year, month_num = map(int, month.split("-"))
        query = query.filter(
            extract("year", Transaction.date) == year,
            extract("month", Transaction.date) == month_num
        )
    if account:
        query = query.filter(Transaction.account == account)
    if category:
        query = query.filter(Transaction.category == category)
    if type:
        query = query.filter(Transaction.type == type)

    return query.order_by(Transaction.date.desc()).offset(skip).limit(limit).all()

@app.get("/api/transactions/stats", response_model=StatsResponse)
def get_stats(
    month: Optional[str] = None,
    account: Optional[str] = None,
    category: Optional[str] = None,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    query = db.query(Transaction).filter(Transaction.user_id == user.id)

    if month:
        year, month_num = map(int, month.split("-"))
        query = query.filter(
            extract("year", Transaction.date) == year,
            extract("month", Transaction.date) == month_num
        )
    if account:
        query = query.filter(Transaction.account == account)
    if category:
        query = query.filter(Transaction.category == category)

    transactions = query.all()
    # Summed in whole piastres: an integer sum of integers, converted once.
    total_income_c = sum(t.amount_c for t in transactions if t.type == "income")
    total_expense_c = sum(t.amount_c for t in transactions if t.type == "expense")

    expense_by_cat: dict = {}
    for t in transactions:
        if t.type == "expense":
            expense_by_cat[t.category] = expense_by_cat.get(t.category, 0) + t.amount_c

    return {
        "totals": {
            "total_income": to_json_amount(total_income_c),
            "total_expense": to_json_amount(total_expense_c),
            "balance": to_json_amount(total_income_c - total_expense_c),
        },
        "expense_by_category": {name: to_json_amount(value) for name, value in expense_by_cat.items()},
    }

@app.get("/api/transactions/monthly-summary")
def monthly_summary(
    months: int = 6,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    end_date = datetime.utcnow()
    start_date = end_date - timedelta(days=months * 30)

    transactions = db.query(Transaction).filter(
        Transaction.user_id == user.id,
        Transaction.date >= start_date,
        Transaction.date <= end_date
    ).all()

    monthly = {}
    for t in transactions:
        month_key = t.date.strftime("%Y-%m")
        if month_key not in monthly:
            monthly[month_key] = {"income": 0, "expense": 0}
        if t.type == "income":
            monthly[month_key]["income"] += t.amount_c
        else:
            monthly[month_key]["expense"] += t.amount_c

    return [
        {
            "month": k,
            "income": to_json_amount(v["income"]),
            "expense": to_json_amount(v["expense"]),
        }
        for k, v in sorted(monthly.items())
    ]

@app.get("/api/transactions/filters")
def get_filters(
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    months = db.query(
        func.strftime("%Y-%m", Transaction.date).label("month")
    ).filter(Transaction.user_id == user.id).distinct().order_by(func.strftime("%Y-%m", Transaction.date).desc()).all()

    accounts = db.query(Transaction.account).filter(Transaction.user_id == user.id).distinct().all()
    categories = db.query(Transaction.category).filter(Transaction.user_id == user.id).distinct().all()

    return {
        "months": [m.month for m in months],
        "accounts": [a.account for a in accounts],
        "categories": [c.category for c in categories]
    }

@app.get("/api/transactions/{txn_id}", response_model=TransactionRead)
def get_transaction(
    txn_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    txn = db.query(Transaction).filter(
        Transaction.id == txn_id,
        Transaction.user_id == user.id
    ).first()
    if not txn:
        raise HTTPException(status_code=404, detail="Transaction not found")
    return txn

@app.patch("/api/transactions/{txn_id}", response_model=TransactionRead)
def update_transaction(
    txn_id: str,
    txn_in: TransactionUpdate,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    txn = db.query(Transaction).filter(
        Transaction.id == txn_id,
        Transaction.user_id == user.id
    ).first()
    if not txn:
        raise HTTPException(status_code=404, detail="Transaction not found")

    changes = txn_in.model_dump(exclude_unset=True)
    if "amount" in changes:
        txn.amount_c = to_piastres(changes.pop("amount"))
    for field, value in changes.items():
        setattr(txn, field, value)
    txn.updated_at = datetime.utcnow()
    db.commit()
    db.refresh(txn)
    return txn

@app.delete("/api/transactions/{txn_id}", status_code=204)
def delete_transaction(
    txn_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    txn = db.query(Transaction).filter(
        Transaction.id == txn_id,
        Transaction.user_id == user.id
    ).first()
    if not txn:
        raise HTTPException(status_code=404, detail="Transaction not found")
    db.delete(txn)
    db.commit()

# Category endpoints
@app.post("/api/categories", response_model=CategoryRead, status_code=201)
def create_category(
    cat: CategoryCreate,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    ensure_default_categories(db, user.id)
    category = Category(
        id=str(uuid.uuid4()),
        user_id=user.id,
        **cat.model_dump()
    )
    db.add(category)
    db.commit()
    db.refresh(category)
    return category

@app.get("/api/categories", response_model=List[CategoryRead])
def list_categories(
    type: Optional[str] = None,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    query = db.query(Category).filter(Category.user_id == user.id)
    if type:
        query = query.filter(Category.type == type)
    return query.order_by(Category.type, Category.name).all()

@app.patch("/api/categories/{cat_id}", response_model=CategoryRead)
def update_category(
    cat_id: str,
    cat_in: CategoryUpdate,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    cat = db.query(Category).filter(
        Category.id == cat_id,
        Category.user_id == user.id
    ).first()
    if not cat:
        raise HTTPException(status_code=404, detail="Category not found")

    for field, value in cat_in.model_dump(exclude_unset=True).items():
        setattr(cat, field, value)
    db.commit()
    db.refresh(cat)
    return cat

@app.delete("/api/categories/{cat_id}", status_code=204)
def delete_category(
    cat_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    cat = db.query(Category).filter(
        Category.id == cat_id,
        Category.user_id == user.id
    ).first()
    if not cat or cat.is_default:
        raise HTTPException(status_code=404, detail="Category not found or cannot delete default")
    db.delete(cat)
    db.commit()

# Budget endpoints
@app.post("/api/budgets", response_model=BudgetRead, status_code=201)
def create_budget(
    budget: BudgetCreate,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    ensure_default_categories(db, user.id)
    data = budget.model_dump()
    data["amount_c"] = to_piastres(data.pop("amount"))
    budget_obj = Budget(
        id=str(uuid.uuid4()),
        user_id=user.id,
        **data
    )
    db.add(budget_obj)
    db.commit()
    db.refresh(budget_obj)
    return budget_obj

@app.get("/api/budgets", response_model=List[BudgetRead])
def list_budgets(
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    return db.query(Budget).filter(Budget.user_id == user.id).order_by(Budget.created_at.desc()).all()

@app.patch("/api/budgets/{budget_id}", response_model=BudgetRead)
def update_budget(
    budget_id: str,
    budget_in: BudgetUpdate,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    budget = db.query(Budget).filter(
        Budget.id == budget_id,
        Budget.user_id == user.id
    ).first()
    if not budget:
        raise HTTPException(status_code=404, detail="Budget not found")

    changes = budget_in.model_dump(exclude_unset=True)
    if "amount" in changes:
        budget.amount_c = to_piastres(changes.pop("amount"))
    for field, value in changes.items():
        setattr(budget, field, value)
    db.commit()
    db.refresh(budget)
    return budget

@app.delete("/api/budgets/{budget_id}", status_code=204)
def delete_budget(
    budget_id: str,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    budget = db.query(Budget).filter(
        Budget.id == budget_id,
        Budget.user_id == user.id
    ).first()
    if not budget:
        raise HTTPException(status_code=404, detail="Budget not found")
    db.delete(budget)
    db.commit()

@app.get("/health")
def health():
    return {"status": "ok"}

# Serve frontend static files
FRONTEND_DIR = os.path.join(os.path.dirname(__file__), "..", "frontend")
if os.path.exists(FRONTEND_DIR):
    app.mount("/static", StaticFiles(directory=FRONTEND_DIR), name="static")

@app.get("/{full_path:path}")
async def serve_frontend(request: Request, full_path: str):
    file_path = os.path.join(FRONTEND_DIR, full_path)
    if os.path.isfile(file_path):
        return FileResponse(file_path)
    return FileResponse(os.path.join(FRONTEND_DIR, "index.html"))

if __name__ == "__main__":
    import uvicorn

    ensure_first_run_account()
    # Debug and reload come from the environment and are off by default: the
    # reloader re-executes the app on every file change and has no business
    # being reachable from the network.
    uvicorn.run("main:app", host=HOST, port=PORT, reload=RELOAD, log_level="debug" if DEBUG else "info")