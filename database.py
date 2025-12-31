from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
import psycopg2
from psycopg2.extras import RealDictCursor, Json
from datetime import datetime
from zoneinfo import ZoneInfo
import uuid
import requests

router = APIRouter(prefix="/api/v1/scheduler", tags=["Scheduler"])

KYIV_TZ = ZoneInfo("Europe/Kyiv")

# =====================================================
# DB
# =====================================================
def get_db_connection():
    return psycopg2.connect(
        database="dev_from_prod",
        user="admin_dubadu_production",
        password="xddNUk]W[Pfg4$",
        host="94.130.37.168",
        port="5432"
    )

# =====================================================
# INIT DB
# =====================================================
def init_db():
    conn = get_db_connection()
    cur = conn.cursor()

    cur.execute("""
    CREATE TABLE IF NOT EXISTS users_autopost (
        id UUID PRIMARY KEY,
        email TEXT UNIQUE NOT NULL,
        password TEXT NOT NULL,
        created_at TIMESTAMPTZ DEFAULT NOW()
    );
    """)

    cur.execute("""
    CREATE TABLE IF NOT EXISTS accounts_autopost (
        id UUID PRIMARY KEY,
        user_id UUID REFERENCES users(id) ON DELETE CASCADE,
        platform TEXT NOT NULL, -- telegram | instagram | tiktok
        display_name TEXT,
        data JSONB NOT NULL,
        created_at TIMESTAMPTZ DEFAULT NOW()
    );
    """)

    cur.execute("""
    CREATE TABLE IF NOT EXISTS posts_autopost (
        id UUID PRIMARY KEY,
        user_id UUID REFERENCES users_autopost(id) ON DELETE CASCADE,
        platform TEXT NOT NULL,
        account_ids UUID[],
        run_at TIMESTAMPTZ NOT NULL,
        text TEXT,
        media_urls TEXT[],
        payload JSONB,
        status TEXT DEFAULT 'scheduled',
        error TEXT,
        created_at TIMESTAMPTZ DEFAULT NOW()
    );
    """)

    conn.commit()
    cur.close()
    conn.close()

# =====================================================
# SCHEMAS
# =====================================================
class RegisterRequest(BaseModel):
    email: str
    password: str

class LoginRequest(BaseModel):
    email: str
    password: str

class AccountCreate(BaseModel):
    user_id: str
    platform: str
    display_name: str | None = None
    data: dict

class PostCreate(BaseModel):
    user_id: str
    platform: str
    account_ids: list[str]
    run_at: datetime  # приходит как киевское время
    text: str | None = ""
    media_urls: list[str] | None = []
    payload: dict

# =====================================================
# AUTH
# =====================================================
@router.post("/register")
def register(data: RegisterRequest):
    conn = get_db_connection()
    cur = conn.cursor()

    user_id = str(uuid.uuid4())
    try:
        cur.execute("""
            INSERT INTO users_autopost (id, email, password)
            VALUES (%s,%s,%s)
        """, (user_id, data.email, data.password))
        conn.commit()
    except psycopg2.errors.UniqueViolation:
        raise HTTPException(400, "User already exists")

    cur.close()
    conn.close()
    return {"id": user_id, "email": data.email}

@router.post("/login")
def login(data: LoginRequest):
    conn = get_db_connection()
    cur = conn.cursor(cursor_factory=RealDictCursor)

    cur.execute("""
        SELECT id, email FROM users_autopost
        WHERE email=%s AND password=%s
    """, (data.email, data.password))

    user = cur.fetchone()
    cur.close()
    conn.close()

    if not user:
        raise HTTPException(401, "Invalid credentials")

    return user

# =====================================================
# ACCOUNTS (Settings Modal)
# =====================================================
@router.post("/accounts")
def create_account(data: AccountCreate):
    conn = get_db_connection()
    cur = conn.cursor()

    # Формируем условие уникальности
    unique_check_sql = ""
    unique_check_params = [data.user_id, data.platform]

    if data.platform == "telegram":
        unique_check_sql = "data->>'username' = %s AND data->>'identifier' = %s"
        unique_check_params += [data.data.get("username", ""), data.data.get("identifier", "")]
    elif data.platform == "tiktok":
        unique_check_sql = "data->>'displayName' = %s AND data->>'cookiesUrl' = %s"
        unique_check_params += [data.data.get("displayName", ""), data.data.get("cookiesUrl", "")]
    elif data.platform == "instagram":
        unique_check_sql = "data->>'displayName' = %s AND data->>'token' = %s AND data->>'accountId' = %s"
        unique_check_params += [
            data.data.get("displayName", ""),
            data.data.get("token", ""),
            data.data.get("accountId", "")
        ]

    # Проверяем наличие такого аккаунта
    cur.execute(f"""
        SELECT id FROM accounts_autopost
        WHERE user_id = %s AND platform = %s AND {unique_check_sql}
    """, unique_check_params)

    existing = cur.fetchone()
    if existing:
        cur.close()
        conn.close()
        # Можно вернуть существующий id или бросить ошибку
        return {"account_id": existing[0], "message": "Аккаунт уже существует"}

    # Если не найден — создаём новый
    acc_id = str(uuid.uuid4())
    cur.execute("""
        INSERT INTO accounts_autopost (id, user_id, platform, display_name, data)
        VALUES (%s,%s,%s,%s,%s)
    """, (
        acc_id,
        data.user_id,
        data.platform,
        data.display_name,
        Json(data.data)
    ))

    conn.commit()
    cur.close()
    conn.close()
    return {"account_id": acc_id}
@router.get("/accounts/{user_id}")
def get_accounts(user_id: str):
    conn = get_db_connection()
    cur = conn.cursor(cursor_factory=RealDictCursor)

    cur.execute("""
        SELECT * FROM accounts_autopost
        WHERE user_id=%s
        ORDER BY created_at DESC
    """, (user_id,))

    rows = cur.fetchall()
    cur.close()
    conn.close()
    return rows

# =====================================================
# POSTS
# =====================================================

def pg_array(arr):
    # Для uuid и text одинаково, экранируем кавычки
    return '{' + ','.join(f'"{x}"' for x in arr) + '}'

@router.post("/posts")
def create_post(data: PostCreate):
    conn = get_db_connection()
    cur = conn.cursor()

    post_id = str(uuid.uuid4())

    # Преобразуем run_at из строки в datetime с таймзоной
    if isinstance(data.run_at, str):
        run_at_dt = datetime.fromisoformat(data.run_at)
    else:
        run_at_dt = data.run_at
    run_at_kyiv = run_at_dt.replace(tzinfo=KYIV_TZ)

    cur.execute("""
        INSERT INTO posts_autopost (
            id, user_id, platform, account_ids,
            run_at, text, media_urls, payload
        )
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
    """, (
        post_id,
        data.user_id,
        data.platform,
        pg_array(data.account_ids),   # uuid[]
        run_at_kyiv,
        data.text,
        pg_array(data.media_urls),    # text[]
        Json(data.payload)            # payload оставляем json
    ))

    conn.commit()
    cur.close()
    conn.close()

    return {"post_id": post_id}


@router.get("/posts/{user_id}")
def get_posts(user_id: str):
    conn = get_db_connection()
    cur = conn.cursor(cursor_factory=RealDictCursor)

    cur.execute("""
        SELECT * FROM posts_autopost
        WHERE user_id=%s
        ORDER BY run_at ASC
    """, (user_id,))

    posts = cur.fetchall()
    cur.close()
    conn.close()
    return posts

@router.delete("/posts/{post_id}")
def delete_post(post_id: str):
    conn = get_db_connection()
    cur = conn.cursor()

    cur.execute("DELETE FROM posts_autopost WHERE id=%s RETURNING id", (post_id,))
    deleted = cur.fetchone()
    conn.commit()
    cur.close()
    conn.close()

    if not deleted:
        raise HTTPException(status_code=404, detail="Пост не найден")

    return {"status": "ok", "deleted_post_id": post_id}

@router.delete("/accounts/{account_id}")
def delete_account(account_id: str):
    conn = get_db_connection()
    cur = conn.cursor()

    cur.execute("DELETE FROM accounts_autopost WHERE id=%s RETURNING id", (account_id,))
    deleted = cur.fetchone()
    conn.commit()
    cur.close()
    conn.close()

    if not deleted:
        raise HTTPException(status_code=404, detail="Аккаунт не найден")

    return {"status": "ok", "deleted_account_id": account_id}

@router.put("/posts/{post_id}")
def update_post(post_id: str, post_data: dict):
    conn = get_db_connection()
    cur = conn.cursor(cursor_factory=RealDictCursor)

    account_ids = post_data.get("account_ids", [])
    media_urls = post_data.get("media_urls", [])
    payload = post_data.get("payload", {})

    cur.execute("""
        UPDATE posts_autopost
        SET
            user_id = %s,
            platform = %s,
            account_ids = %s,
            run_at = %s,
            text = %s,
            media_urls = %s,
            payload = %s
        WHERE id = %s
        RETURNING *
    """, (
        post_data["user_id"],
        post_data["platform"],
        account_ids,          # ✅ TEXT[] / UUID[]
        post_data["run_at"],
        post_data["text"],
        media_urls,           # ✅ TEXT[]
        Json(payload),        # ✅ ВОТ ЭТО КЛЮЧЕВО
        post_id
    ))

    updated_post = cur.fetchone()
    conn.commit()
    cur.close()
    conn.close()

    if not updated_post:
        raise HTTPException(status_code=404, detail="Пост не найден")

    return updated_post

# =====================================================
# CRON (Kyiv-safe)
# =====================================================
def cron_check_and_post():
    conn = get_db_connection()
    cur = conn.cursor(cursor_factory=RealDictCursor)

    cur.execute("""
        SELECT p.*, a.data AS account_data
        FROM posts_autopost p
        JOIN accounts_autopost a ON a.id = ANY(p.account_ids)
        WHERE p.status='scheduled'
          AND p.run_at <= NOW()
        ORDER BY p.run_at ASC
    """)

    posts = cur.fetchall()

    for post in posts:
        try:
            if post["platform"] == "telegram":
                url = "https://dev-ai.dubadu.com/api/v1/autopost/telegram/post"
            elif post["platform"] == "instagram":
                url = "https://dev-ai.dubadu.com/api/v1/autopost/instagram/post"
            elif post["platform"] == "tiktok":
                url = "https://dev-ai.dubadu.com/tiktok/upload"
            else:
                raise Exception("Unknown platform")

            payload = post["payload"]
            payload["text"] = post["text"]
            payload["media_urls"] = post["media_urls"]
            payload.update(post["account_data"])

            r = requests.post(url, json=payload, timeout=30)
            if r.status_code >= 300:
                raise Exception(r.text)

            cur.execute("""
                UPDATE posts_autopost SET status='sent' WHERE id=%s
            """, (post["id"],))

        except Exception as e:
            cur.execute("""
                UPDATE posts_autopost SET status='error', error=%s WHERE id=%s
            """, (str(e), post["id"]))

    conn.commit()
    cur.close()
    conn.close()