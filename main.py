import asyncio
import hashlib
import hmac
import json
import os
import time
from datetime import datetime
from typing import Optional
from urllib.parse import parse_qsl

from aiogram import Bot, Dispatcher, types
from aiogram.filters import CommandStart
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo
from fastapi import Depends, FastAPI, File, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel
from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    create_engine,
)
from sqlalchemy.orm import Session, declarative_base, sessionmaker

# ==========================================
# КОНФИГУРАЦИЯ
# ==========================================
BOT_TOKEN = os.getenv("BOT_TOKEN", "9100900351:AAHIviTUvgTDN4zzFTbaPw5MZ2MBhCgNabc")
WEBAPP_URL = os.getenv("WEBAPP_URL", "https://your-domain.com")
DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./lingora.db")
UPLOAD_DIR = "uploads/speaking"
os.makedirs(UPLOAD_DIR, exist_ok=True)

# ==========================================
# БАЗА ДАННЫХ (SQLAlchemy)
# ==========================================
engine = create_engine(
    DATABASE_URL, connect_args={"check_same_thread": False} if "sqlite" in DATABASE_URL else {}
)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


class User(Base):
    __tablename__ = "users"
    id = Column(Integer, primary_key=True, index=True)
    telegram_id = Column(Integer, unique=True, index=True, nullable=False)
    username = Column(String, nullable=True)
    first_name = Column(String, default="Student")
    role = Column(String, default="STUDENT")
    goal = Column(String, default="IELTS Academic")
    level = Column(String, default="B1")
    target_score = Column(String, default="Band 7.5")
    xp = Column(Integer, default=0)
    lingo_coins = Column(Integer, default=100)
    streak_days = Column(Integer, default=1)
    league = Column(String, default="BRONZE")
    is_blocked = Column(Boolean, default=False)
    created_at = Column(DateTime, default=datetime.utcnow)


class ExamAttempt(Base):
    __tablename__ = "exam_attempts"
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"))
    exam_title = Column(String)
    status = Column(String, default="IN_PROGRESS")
    band_score = Column(Float, nullable=True)
    violation_count = Column(Integer, default=0)
    violation_logs = Column(Text, default="[]")
    disqualification_reason = Column(String, nullable=True)
    started_at = Column(DateTime, default=datetime.utcnow)
    finished_at = Column(DateTime, nullable=True)


class CoinTransaction(Base):
    __tablename__ = "coin_transactions"
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"))
    amount = Column(Integer)
    tx_type = Column(String)
    idempotency_key = Column(String, unique=True, index=True)
    description = Column(String)
    created_at = Column(DateTime, default=datetime.utcnow)


class Reward(Base):
    __tablename__ = "rewards"
    id = Column(Integer, primary_key=True, index=True)
    title = Column(String)
    category = Column(String)
    cost_lc = Column(Integer)
    stock_count = Column(Integer)
    is_active = Column(Boolean, default=True)


class RewardRedemption(Base):
    __tablename__ = "reward_redemptions"
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"))
    reward_id = Column(Integer, ForeignKey("rewards.id"))
    cost_paid_lc = Column(Integer)
    status = Column(String, default="PENDING")
    created_at = Column(DateTime, default=datetime.utcnow)


class SpeakingSubmission(Base):
    __tablename__ = "speaking_submissions"
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"))
    topic = Column(String)
    audio_path = Column(String)
    band_score = Column(Float, nullable=True)
    feedback = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)


Base.metadata.create_all(bind=engine)


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


# ==========================================
# ВАЛИДАЦИЯ TELEGRAM INITDATA
# ==========================================
def validate_telegram_init_data(init_data: str, bot_token: str) -> dict:
    parsed_data = dict(parse_qsl(init_data))
    received_hash = parsed_data.pop("hash", None)
    if not received_hash:
        raise HTTPException(status_code=401, detail="Отсутствует подпись Telegram")

    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(parsed_data.items()))
    secret_key = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    calculated_hash = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()

    if not hmac.compare_digest(calculated_hash, received_hash):
        raise HTTPException(status_code=401, detail="Недействительная подпись initData")

    return json.loads(parsed_data.get("user", "{}"))


# ==========================================
# PYDANTIC СХЕМЫ
# ==========================================
class AuthRequest(BaseModel):
    init_data: Optional[str] = None
    demo_telegram_id: Optional[int] = 10001
    demo_name: Optional[str] = "Alex Student"


class LessonCompleteRequest(BaseModel):
    telegram_id: int
    lesson_id: str
    xp_reward: int = 20
    coin_reward: int = 10


class ExamStartRequest(BaseModel):
    telegram_id: int
    exam_title: str


class ExamViolationRequest(BaseModel):
    attempt_id: int
    violation_type: str
    duration_ms: int


class ExamFinishRequest(BaseModel):
    attempt_id: int
    correct_answers: int
    total_questions: int
    is_ielts: bool = True


class RedeemRequest(BaseModel):
    telegram_id: int
    reward_id: int


class AdminRedemptionAction(BaseModel):
    redemption_id: int
    status: str


# ==========================================
# FASTAPI ПРИЛОЖЕНИЕ
# ==========================================
app = FastAPI(title="LINGORA API", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.on_event("startup")
def seed_initial_data():
    db = SessionLocal()
    if db.query(Reward).count() == 0:
        db.add_all(
            [
                Reward(title="IELTS Band 9 Essay Book", category="Books", cost_lc=400, stock_count=10),
                Reward(title="Сертификат 500 ₽ на канцелярию", category="Gift Cards", cost_lc=600, stock_count=5),
                Reward(title="Streak Freeze (3 дня)", category="Virtual", cost_lc=150, stock_count=999),
            ]
        )
        db.commit()
    db.close()


@app.get("/")
def serve_mini_app():
    if os.path.exists("lingora.html"):
        return FileResponse("lingora.html")
    return {"status": "LINGORA API is running. Place lingora.html in the root folder."}


@app.post("/api/auth")
def auth_user(payload: AuthRequest, db: Session = Depends(get_db)):
    if payload.init_data and BOT_TOKEN != "YOUR_TELEGRAM_BOT_TOKEN":
        tg_user = validate_telegram_init_data(payload.init_data, BOT_TOKEN)
        tg_id = tg_user["id"]
        first_name = tg_user.get("first_name", "Student")
        username = tg_user.get("username")
    else:
        tg_id = payload.demo_telegram_id
        first_name = payload.demo_name
        username = "demo_user"

    user = db.query(User).filter(User.telegram_id == tg_id).first()
    if not user:
        user = User(telegram_id=tg_id, first_name=first_name, username=username)
        db.add(user)
        db.commit()
        db.refresh(user)

    if user.is_blocked:
        raise HTTPException(status_code=403, detail="Аккаунт заблокирован администратором")

    return {
        "id": user.id,
        "telegram_id": user.telegram_id,
        "first_name": user.first_name,
        "role": user.role,
        "goal": user.goal,
        "level": user.level,
        "xp": user.xp,
        "lingo_coins": user.lingo_coins,
        "streak_days": user.streak_days,
        "league": user.league,
    }


@app.post("/api/lessons/complete")
def complete_lesson(payload: LessonCompleteRequest, db: Session = Depends(get_db)):
    user = db.query(User).filter(User.telegram_id == payload.telegram_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="Пользователь не найден")

    idem_key = f"lesson_{user.id}_{payload.lesson_id}"
    existing_tx = db.query(CoinTransaction).filter(CoinTransaction.idempotency_key == idem_key).first()
    if existing_tx:
        return {"status": "already_claimed", "xp": user.xp, "lingo_coins": user.lingo_coins}

    user.xp += payload.xp_reward
    user.lingo_coins += payload.coin_reward

    tx = CoinTransaction(
        user_id=user.id,
        amount=payload.coin_reward,
        tx_type="EARN_LESSON",
        idempotency_key=idem_key,
        description=f"Урок завершён: {payload.lesson_id}",
    )
    db.add(tx)
    db.commit()

    return {"status": "ok", "xp": user.xp, "lingo_coins": user.lingo_coins}


@app.post("/api/exams/start")
def start_exam(payload: ExamStartRequest, db: Session = Depends(get_db)):
    user = db.query(User).filter(User.telegram_id == payload.telegram_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="Пользователь не найден")

    attempt = ExamAttempt(user_id=user.id, exam_title=payload.exam_title)
    db.add(attempt)
    db.commit()
    db.refresh(attempt)
    return {"attempt_id": attempt.id, "status": attempt.status}


@app.post("/api/exams/violation")
def report_exam_violation(payload: ExamViolationRequest, db: Session = Depends(get_db)):
    if payload.duration_ms < 2500:
        return {"action": "IGNORED"}

    attempt = db.query(ExamAttempt).filter(ExamAttempt.id == payload.attempt_id).first()
    if not attempt or attempt.status != "IN_PROGRESS":
        return {"action": "NO_ACTIVE_EXAM"}

    logs = json.loads(attempt.violation_logs)
    logs.append({"type": payload.violation_type, "duration_ms": payload.duration_ms, "ts": time.time()})

    attempt.violation_count += 1
    attempt.violation_logs = json.dumps(logs)

    if attempt.violation_count >= 2:
        attempt.status = "DISQUALIFIED"
        attempt.band_score = 0.0
        attempt.disqualification_reason = f"Повторное нарушение ({payload.violation_type})"
        attempt.finished_at = datetime.utcnow()
        db.commit()
        return {"action": "DISQUALIFIED", "message": "Экзамен завершён с результатом 0 из-за повторного выхода."}

    db.commit()
    return {"action": "WARNING", "message": "Предупреждение (1/2): не покидайте экран экзамена!"}


@app.post("/api/exams/finish")
def finish_exam(payload: ExamFinishRequest, db: Session = Depends(get_db)):
    attempt = db.query(ExamAttempt).filter(ExamAttempt.id == payload.attempt_id).first()
    if not attempt or attempt.status != "IN_PROGRESS":
        raise HTTPException(status_code=400, detail="Экзамен уже завершён или дисквалифицирован")

    ratio = payload.correct_answers / max(payload.total_questions, 1)
    score = round(5.0 + ratio * 4.0, 1) if payload.is_ielts else round(ratio * 100, 1)

    attempt.status = "COMPLETED"
    attempt.band_score = score
    attempt.finished_at = datetime.utcnow()

    user = db.query(User).filter(User.id == attempt.user_id).first()
    if user:
        user.xp += 50
        user.lingo_coins += 40

    db.commit()
    return {"status": "COMPLETED", "score": score, "xp_earned": 50, "coins_earned": 40}


@app.post("/api/speaking/upload")
async def upload_speaking_audio(
    telegram_id: int, topic: str, file: UploadFile = File(...), db: Session = Depends(get_db)
):
    user = db.query(User).filter(User.telegram_id == telegram_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="Пользователь не найден")

    filename = f"{telegram_id}_{int(time.time())}.webm"
    filepath = os.path.join(UPLOAD_DIR, filename)

    with open(filepath, "wb") as f:
        f.write(await file.read())

    sub = SpeakingSubmission(
        user_id=user.id,
        topic=topic,
        audio_path=filepath,
        band_score=None,
        feedback="Аудиозапись принята в очередь на проверку.",
    )
    db.add(sub)
    db.commit()
    db.refresh(sub)
    return {"submission_id": sub.id, "status": "UPLOADED"}


@app.post("/api/store/redeem")
def redeem_reward(payload: RedeemRequest, db: Session = Depends(get_db)):
    user = db.query(User).filter(User.telegram_id == payload.telegram_id).first()
    reward = db.query(Reward).filter(Reward.id == payload.reward_id, Reward.is_active.is_(True)).first()

    if not user or not reward:
        raise HTTPException(status_code=404, detail="Пользователь или товар не найден")
    if reward.stock_count <= 0:
        raise HTTPException(status_code=400, detail="Товар закончился")
    if user.lingo_coins < reward.cost_lc:
        raise HTTPException(status_code=400, detail="Недостаточно Lingo Coins")

    user.lingo_coins -= reward.cost_lc
    reward.stock_count -= 1

    redemption = RewardRedemption(
        user_id=user.id, reward_id=reward.id, cost_paid_lc=reward.cost_lc, status="PENDING"
    )
    db.add(redemption)
    db.flush()

    tx = CoinTransaction(
        user_id=user.id,
        amount=-reward.cost_lc,
        tx_type="SPEND_REWARD",
        idempotency_key=f"redeem_{redemption.id}",
        description=f"Обмен награды: {reward.title}",
    )
    db.add(tx)
    db.commit()
    return {"redemption_id": redemption.id, "status": "PENDING", "remaining_coins": user.lingo_coins}


@app.get("/api/admin/dashboard")
def admin_dashboard(db: Session = Depends(get_db)):
    return {
        "total_users": db.query(User).count(),
        "total_exams": db.query(ExamAttempt).count(),
        "disqualifications": db.query(ExamAttempt).filter(ExamAttempt.status == "DISQUALIFIED").count(),
        "pending_redemptions": db.query(RewardRedemption).filter(RewardRedemption.status == "PENDING").count(),
    }


@app.post("/api/admin/redemptions/moderate")
def moderate_redemption(payload: AdminRedemptionAction, db: Session = Depends(get_db)):
    red = db.query(RewardRedemption).filter(RewardRedemption.id == payload.redemption_id).first()
    if not red:
        raise HTTPException(status_code=404, detail="Заявка не найдена")

    if payload.status == "REJECTED" and red.status == "PENDING":
        user = db.query(User).filter(User.id == red.user_id).first()
        reward = db.query(Reward).filter(Reward.id == red.reward_id).first()
        if user:
            user.lingo_coins += red.cost_paid_lc
        if reward:
            reward.stock_count += 1

    red.status = payload.status
    db.commit()
    return {"status": red.status}


# ==========================================
# TELEGRAM BOT (AIOGRAM 3)
# ==========================================
bot = Bot(token=BOT_TOKEN) if BOT_TOKEN != "YOUR_TELEGRAM_BOT_TOKEN" else None
dp = Dispatcher()


@dp.message(CommandStart())
async def cmd_start(message: types.Message):
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🚀 Открыть LINGORA",
                    web_app=WebAppInfo(url=WEBAPP_URL),
                )
            ]
        ]
    )
    await message.answer(
        f"Привет, <b>{message.from_user.first_name}</b>! 👋\n\n"
        "Добро пожаловать в <b>LINGORA</b> — платформу для подготовки к <b>IELTS</b> и <b>CEFR (A1–C2)</b>.\n"
        "Нажми кнопку ниже, чтобы запустить приложение:",
        parse_mode="HTML",
        reply_markup=kb,
    )


async def run_bot():
    if bot:
        await dp.start_polling(bot)


if __name__ == "__main__":
    import uvicorn

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    if bot:
        loop.create_task(run_bot())

    config = uvicorn.Config(app=app, host="0.0.0.0", port=8000, loop="asyncio")
    server = uvicorn.Server(config)
    loop.run_until_complete(server.serve())
