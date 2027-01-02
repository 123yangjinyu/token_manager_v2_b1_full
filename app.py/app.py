"""
多用户 - Agent Token 管理系统 V2-B1（实时定价 + 对账差值高亮）
运行：streamlit run app.py
"""
import base64
import hashlib
import hmac
import io
import json
import math
import os
import re
import secrets
import sqlite3
import time
import urllib.parse
import uuid
from datetime import datetime, timedelta

import pandas as pd
import requests
import streamlit as st
from cryptography.fernet import Fernet

# 数据文件统一放在脚本同目录，避免换工作目录后“丢库”
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
KEY_FILE = os.path.join(BASE_DIR, "key.key")
DB_FILE = os.path.join(BASE_DIR, "token_manager_v2_b1_full.db")


# ========== 密钥与加解密 ==========
def get_cipher():
    try:
        with open(KEY_FILE, "rb") as f:
            key = f.read()
    except FileNotFoundError:
        key = Fernet.generate_key()
        with open(KEY_FILE, "wb") as f:
            f.write(key)
    try:
        return Fernet(key)
    except (TypeError, ValueError):
        key = Fernet.generate_key()
        with open(KEY_FILE, "wb") as f:
            f.write(key)
        return Fernet(key)


cipher = get_cipher()


def encrypt(s: str):
    return cipher.encrypt(s.encode()).decode()


def decrypt(s: str):
    try:
        return cipher.decrypt(s.encode()).decode()
    except Exception:
        return "***解密失败***"


# ========== 默认定价与平台适配 ==========
DEFAULT_PRICE_TABLE = [
    {"platform": "DeepSeek", "model": "deepseek-chat", "price_input": 0.14, "price_output": 0.28},
    {"platform": "DeepSeek", "model": "deepseek-reasoner", "price_input": 2.0, "price_output": 2.0},
    {"platform": "智谱", "model": "glm-4-flash", "price_input": 0.01, "price_output": 0.01},
    {"platform": "智谱", "model": "glm-4", "price_input": 0.5, "price_output": 1.5},
    {"platform": "演示模式（无需 Key）", "model": "demo-echo", "price_input": 0.01, "price_output": 0.02},
]

PLATFORM_ADAPTER = {
    "DeepSeek": {
        "chat_url": "https://api.deepseek.com/v1/chat/completions",
        "bill_url": "https://api.deepseek.com/v1/user/balance",
        "models_url": "https://api.deepseek.com/models",
        "auth_prefix": "Bearer ",
    },
    "豆包（火山方舟）": {
        "chat_url": "https://ark.cn-beijing.volces.com/api/v3/chat/completions",
        "bill_url": None,
        "models_url": "https://ark.cn-beijing.volces.com/api/v3/models",
        "auth_prefix": "Bearer ",
    },
    "智谱": {
        "chat_url": "https://open.bigmodel.cn/api/paas/v4/chat/completions",
        "bill_url": None,
        "models_url": "https://open.bigmodel.cn/api/paas/v4/models",
        "auth_prefix": "Bearer ",
    },
    "演示模式（无需 Key）": {
        "chat_url": "DEMO",
        "bill_url": None,
        "models_url": None,
        "auth_prefix": "Bearer ",
    },
}

# 平台别名：历史数据里的旧名、用户手填的各种写法，统一归到标准平台名
PLATFORM_ALIASES = {
    "火山方舟": "豆包（火山方舟）",
    "豆包": "豆包（火山方舟）",
    "ark": "豆包（火山方舟）",
    "volcengine": "豆包（火山方舟）",
    "doubao": "豆包（火山方舟）",
    "方舟": "豆包（火山方舟）",
    "deepseek": "DeepSeek",
    "智谱ai": "智谱",
    "智谱清言": "智谱",
    "zhipu": "智谱",
    "bigmodel": "智谱",
    "演示": "演示模式（无需 Key）",
    "demo": "演示模式（无需 Key）",
    "演示模式": "演示模式（无需 Key）",
}


def normalize_platform(name) -> str:
    """把用户/表格里的平台写法归一成标准键，认不出就原样返回。"""
    raw = str(name or "").strip()
    if not raw:
        return ""
    low = raw.lower().replace(" ", "")
    for k in PLATFORM_ADAPTER:
        if low == k.lower().replace(" ", ""):
            return k
    return PLATFORM_ALIASES.get(low, PLATFORM_ALIASES.get(raw, raw))


# ========== 数据库初始化 ==========
def init_db():
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    c.execute('''CREATE TABLE IF NOT EXISTS users
        (id INTEGER PRIMARY KEY AUTOINCREMENT,
         username TEXT UNIQUE,
         total_quota INTEGER,
         remark TEXT,
         created_at TEXT)''')
    c.execute('''CREATE TABLE IF NOT EXISTS agents
        (id INTEGER PRIMARY KEY AUTOINCREMENT,
         user_id INTEGER,
         agent_name TEXT,
         platform TEXT,
         api_key TEXT,
         model TEXT,
         agent_quota INTEGER,
         endpoint TEXT,
         enabled INTEGER DEFAULT 1)''')
    c.execute('''CREATE TABLE IF NOT EXISTS token_records
        (id INTEGER PRIMARY KEY AUTOINCREMENT,
         agent_id INTEGER,
         user_id INTEGER,
         prompt_tokens INTEGER,
         completion_tokens INTEGER,
         call_time TEXT,
         cost REAL DEFAULT 0,
         status TEXT,
         prompt TEXT,
         response TEXT,
         equivalent_prompt_tokens INTEGER,
         equivalent_completion_tokens INTEGER)''')
    c.execute('''CREATE TABLE IF NOT EXISTS platform_bill_cache
        (id INTEGER PRIMARY KEY AUTOINCREMENT,
         platform TEXT,
         api_key_hash TEXT,
         bill_date TEXT,
         raw_json TEXT,
         fetch_time TEXT,
         balance REAL)''')
    c.execute('''CREATE TABLE IF NOT EXISTS price_table
        (id INTEGER PRIMARY KEY AUTOINCREMENT,
         platform TEXT,
         model TEXT,
         price_input REAL,
         price_output REAL,
         token_multiplier REAL DEFAULT 1.0,
         update_at TEXT)''')
    # 手机号验证码注册登录
    c.execute('''CREATE TABLE IF NOT EXISTS sms_code
        (id INTEGER PRIMARY KEY AUTOINCREMENT,
         phone TEXT,
         code TEXT,
         expire_at TEXT,
         used INTEGER DEFAULT 0,
         tries INTEGER DEFAULT 0,
         created_at TEXT)''')
    c.execute('''CREATE TABLE IF NOT EXISTS sms_config
        (id INTEGER PRIMARY KEY CHECK (id = 1),
         provider TEXT,
         access_key TEXT,
         access_secret TEXT,
         sign_name TEXT,
         template_code TEXT,
         sdk_app_id TEXT,
         region TEXT)''')
    c.execute('''CREATE TABLE IF NOT EXISTS app_settings
        (setting_key TEXT PRIMARY KEY, setting_value TEXT NOT NULL)''')
    # users 补手机号字段（老库只加列，不动现有数据）
    cols = [r[1] for r in c.execute("PRAGMA table_info(users)").fetchall()]
    if "phone" not in cols:
        c.execute("ALTER TABLE users ADD COLUMN phone TEXT")
    if "phone_verified" not in cols:
        c.execute("ALTER TABLE users ADD COLUMN phone_verified INTEGER DEFAULT 0")
    if "login_at" not in cols:
        c.execute("ALTER TABLE users ADD COLUMN login_at TEXT")
    # 社交账号：微信号 / QQ 号作为账号标识；wx_openid 预留给将来接入扫码登录
    if "wechat_id" not in cols:
        c.execute("ALTER TABLE users ADD COLUMN wechat_id TEXT")
    if "qq" not in cols:
        c.execute("ALTER TABLE users ADD COLUMN qq TEXT")
    if "wx_openid" not in cols:
        c.execute("ALTER TABLE users ADD COLUMN wx_openid TEXT")
    if "role" not in cols:
        c.execute("ALTER TABLE users ADD COLUMN role TEXT NOT NULL DEFAULT 'member'")
    record_cols = {r[1] for r in c.execute("PRAGMA table_info(token_records)").fetchall()}
    if "equivalent_prompt_tokens" not in record_cols:
        c.execute("ALTER TABLE token_records ADD COLUMN equivalent_prompt_tokens INTEGER")
    if "equivalent_completion_tokens" not in record_cols:
        c.execute("ALTER TABLE token_records ADD COLUMN equivalent_completion_tokens INTEGER")
    price_cols = {r[1] for r in c.execute("PRAGMA table_info(price_table)").fetchall()}
    if "token_multiplier" not in price_cols:
        c.execute("ALTER TABLE price_table ADD COLUMN token_multiplier REAL DEFAULT 1.0")
    c.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_users_phone ON users(phone)")
    conn.commit()
    conn.close()


def init_price_table():
    conn = sqlite3.connect(DB_FILE)
    c = conn.cursor()
    for row in DEFAULT_PRICE_TABLE:
        c.execute("SELECT id FROM price_table WHERE platform=? AND model=?",
                  (row["platform"], row["model"]))
        if c.fetchone() is None:
            now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            c.execute('''INSERT INTO price_table
                         (platform, model, price_input, price_output, token_multiplier, update_at)
                         VALUES (?,?,?,?,1.0,?)''',
                      (row["platform"], row["model"], row["price_input"], row["price_output"], now))
    conn.commit()
    conn.close()


init_db()
init_price_table()


def migrate_platform_names():
    """把历史数据里的旧平台名（火山方舟/豆包等）统一成标准名，并清掉迁移产生的重复单价行。"""
    conn = db_conn()
    c = conn.cursor()
    changed = 0
    for tbl in ("agents", "price_table", "platform_bill_cache"):
        rows = c.execute(f"SELECT DISTINCT platform FROM {tbl}").fetchall()
        for (p,) in rows:
            std = normalize_platform(p)
            if std and std != p:
                c.execute(f"UPDATE {tbl} SET platform = ? WHERE platform = ?", (std, p))
                changed += 1
    # 迁移后可能产生 (platform, model) 重复，保留 id 最小的一条
    dup = c.execute('''SELECT platform, model FROM price_table
                       GROUP BY platform, model HAVING COUNT(*) > 1''').fetchall()
    for pl, md in dup:
        ids = c.execute("SELECT id FROM price_table WHERE platform=? AND model=? ORDER BY id",
                        (pl, md)).fetchall()
        for (i,) in ids[1:]:
            c.execute("DELETE FROM price_table WHERE id = ?", (i,))
    conn.commit()
    conn.close()
    return changed



# ========== DB 工具 ==========
def db_conn():
    return sqlite3.connect(DB_FILE)


def add_user(username, total_quota, remark, phone="", wechat_id="", qq=""):
    """新增用户。手机号/微信号/QQ 号都可选，但手机号一旦填写就成了验证码登录的凭据，必须唯一。"""
    require_enterprise_admin()
    total_quota = int(total_quota or 0)
    if total_quota < 0:
        raise ValueError("用户总配额不能为负数")
    conn = db_conn()
    c = conn.cursor()
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    phone = (phone or "").strip()
    if phone and c.execute("SELECT id FROM users WHERE phone=?", (phone,)).fetchone():
        conn.close()
        raise ValueError(f"手机号 {phone} 已经被其他用户占用")
    c.execute("""INSERT INTO users (username, total_quota, remark, created_at, phone, phone_verified,
                                   wechat_id, qq)
                 VALUES (?,?,?,?,?,?,?,?)""",
              (username, total_quota, remark, now, phone or None,
                1 if phone else 0, (wechat_id or "").strip() or None, (qq or "").strip() or None))
    conn.commit()
    conn.close()


def update_user_quota(user_id, total_quota):
    require_enterprise_admin()
    total_quota = int(total_quota or 0)
    if total_quota < 0:
        raise ValueError("用户总配额不能为负数")
    conn = db_conn()
    conn.execute("UPDATE users SET total_quota=? WHERE id=?", (total_quota, int(user_id)))
    conn.commit()
    conn.close()


def get_app_setting(key, default=""):
    conn = db_conn()
    row = conn.execute("SELECT setting_value FROM app_settings WHERE setting_key=?", (key,)).fetchone()
    conn.close()
    return row[0] if row else default


def set_app_setting(key, value):
    require_enterprise_admin()
    conn = db_conn()
    conn.execute("""INSERT INTO app_settings (setting_key, setting_value) VALUES (?,?)
                    ON CONFLICT(setting_key) DO UPDATE SET setting_value=excluded.setting_value""",
                 (key, str(value)))
    conn.commit()
    conn.close()


def get_app_mode():
    mode = get_app_setting("app_mode", "personal")
    return mode if mode in ("personal", "enterprise") else "personal"


def is_enterprise_admin(user_id):
    if user_id is None:
        return False
    user = get_user_by_id(user_id)
    return user is not None and str(user.get("role") or "member") == "admin"


def require_user_access(user_id):
    if get_app_mode() != "enterprise":
        return
    actor_id = st.session_state.get("login_user_id")
    if not is_enterprise_admin(actor_id) and int(actor_id or 0) != int(user_id):
        raise PermissionError("企业成员只能访问自己的账号数据")


def require_enterprise_admin():
    if get_app_mode() == "enterprise" and not is_enterprise_admin(
            st.session_state.get("login_user_id")):
        raise PermissionError("只有企业管理员可以执行此操作")


def require_agent_access(agent_id):
    conn = db_conn()
    row = conn.execute("SELECT user_id FROM agents WHERE id=?", (int(agent_id),)).fetchone()
    conn.close()
    if row is None:
        raise ValueError("Agent 不存在")
    require_user_access(row[0])


def set_user_role(user_id, role):
    if role not in ("admin", "member"):
        raise ValueError("用户角色无效")
    if get_app_mode() == "enterprise":
        actor_id = st.session_state.get("login_user_id")
        if not is_enterprise_admin(actor_id):
            raise PermissionError("只有企业管理员可以修改用户角色")
    target_user = get_user_by_id(user_id)
    if target_user is None:
        raise ValueError("用户不存在")
    if role == "admin" and (
            target_user is None or not normalize_phone(target_user.get("phone"))):
        raise ValueError("企业管理员必须绑定有效手机号")
    conn = db_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        current = conn.execute("SELECT role FROM users WHERE id=?", (int(user_id),)).fetchone()
        if current and current[0] == "admin" and role != "admin":
            admins = conn.execute("SELECT COUNT(*) FROM users WHERE role='admin'").fetchone()[0]
            if admins <= 1:
                raise ValueError("至少需要保留一名企业管理员")
        conn.execute("UPDATE users SET role=? WHERE id=?", (role, int(user_id)))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def bootstrap_enterprise(admin_user_id, setup_key):
    expected = os.environ.get("TOKEN_MANAGER_SETUP_KEY", "")
    if not expected:
        raise ValueError("请先在启动环境中配置 TOKEN_MANAGER_SETUP_KEY")
    if not hmac.compare_digest(str(setup_key).encode("utf-8"), expected.encode("utf-8")):
        raise PermissionError("初始化口令不正确")
    conn = db_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        initialized = conn.execute(
            "SELECT setting_value FROM app_settings WHERE setting_key='enterprise_setup_complete'"
        ).fetchone()
        if initialized and initialized[0] == "1":
            raise ValueError("企业版已完成初始化，请由现有管理员切换版本或管理角色")
        user = conn.execute("SELECT phone FROM users WHERE id=?", (int(admin_user_id),)).fetchone()
        if user is None or not normalize_phone(user[0]):
            raise ValueError("企业管理员必须是已有且绑定有效手机号的账号")
        conn.execute("UPDATE users SET role='member'")
        conn.execute("UPDATE users SET role='admin' WHERE id=?", (int(admin_user_id),))
        conn.execute("""INSERT INTO app_settings (setting_key, setting_value)
                        VALUES ('enterprise_setup_complete', '1')
                        ON CONFLICT(setting_key) DO UPDATE SET setting_value='1'""")
        conn.execute("""INSERT INTO app_settings (setting_key, setting_value)
                        VALUES ('app_mode', 'enterprise')
                        ON CONFLICT(setting_key) DO UPDATE SET setting_value='enterprise'""")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def switch_app_mode(mode, actor_id):
    if mode not in ("personal", "enterprise"):
        raise ValueError("版本设置无效")
    if get_app_setting("enterprise_setup_complete", "0") != "1":
        raise ValueError("请先使用初始化口令完成企业版初始化")
    if not is_enterprise_admin(actor_id):
        raise PermissionError("只有企业管理员可以切换版本")
    set_app_setting("app_mode", mode)


def bind_social_account(user_id, wechat_id, qq):
    require_user_access(user_id)
    conn = db_conn()
    conn.execute("UPDATE users SET wechat_id=?, qq=? WHERE id=?",
                 ((wechat_id or "").strip() or None, (qq or "").strip() or None, int(user_id)))
    conn.commit()
    conn.close()


def get_users(user_id=None):
    if get_app_mode() == "enterprise" and not is_enterprise_admin(
            st.session_state.get("login_user_id")):
        actor_id = int(st.session_state.get("login_user_id") or 0)
        if user_id is not None and int(user_id) != actor_id:
            raise PermissionError("企业成员只能查看自己的账号")
        user_id = actor_id
    if user_id is None:
        return pd.read_sql("SELECT * FROM users", db_conn())
    return pd.read_sql("SELECT * FROM users WHERE id=?", db_conn(), params=(int(user_id),))


def get_user_by_id(user_id):
    df = pd.read_sql("SELECT * FROM users WHERE id = ?", db_conn(), params=(int(user_id),))
    return None if df.empty else df.iloc[0]


# ========== 手机号验证码注册登录 ==========
SMS_PROVIDERS = ["本地模拟（验证码直接显示在页面，不发短信）", "阿里云短信", "腾讯云短信"]
CODE_TTL_MIN = 5
CODE_RESEND_SEC = 60


def mask_phone(p) -> str:
    s = str(p or "")
    return s[:3] + "****" + s[-4:] if len(s) >= 7 else s


def normalize_phone(raw) -> str:
    """清理成 11 位大陆手机号；不合法返回空串。"""
    s = re.sub(r"[^0-9]", "", str(raw or ""))
    if s.startswith("0086"):
        s = s[4:]
    elif s.startswith("86") and len(s) == 13:
        s = s[2:]
    return s if (len(s) == 11 and s.startswith("1")) else ""


def get_sms_config() -> dict:
    conn = db_conn()
    c = conn.cursor()
    row = c.execute("""SELECT provider, access_key, access_secret, sign_name,
                              template_code, sdk_app_id, region FROM sms_config WHERE id = 1""").fetchone()
    conn.close()
    if not row:
        return {"provider": SMS_PROVIDERS[0], "access_key": "", "access_secret": "",
                "sign_name": "", "template_code": "", "sdk_app_id": "", "region": ""}
    return {"provider": row[0] or SMS_PROVIDERS[0], "access_key": row[1] or "",
            "access_secret": decrypt(row[2]) if row[2] else "",
            "sign_name": row[3] or "", "template_code": row[4] or "",
            "sdk_app_id": row[5] or "", "region": row[6] or ""}


def save_sms_config(cfg):
    require_enterprise_admin()
    conn = db_conn()
    c = conn.cursor()
    c.execute("""INSERT INTO sms_config (id, provider, access_key, access_secret, sign_name,
                                         template_code, sdk_app_id, region)
                 VALUES (1,?,?,?,?,?,?,?)
                 ON CONFLICT(id) DO UPDATE SET
                   provider=excluded.provider, access_key=excluded.access_key,
                   access_secret=excluded.access_secret, sign_name=excluded.sign_name,
                   template_code=excluded.template_code, sdk_app_id=excluded.sdk_app_id,
                   region=excluded.region""",
              (cfg["provider"], cfg["access_key"],
               encrypt(cfg["access_secret"]) if cfg["access_secret"] else "",
               cfg["sign_name"], cfg["template_code"], cfg["sdk_app_id"], cfg["region"]))
    conn.commit()
    conn.close()


def _pe(s):
    """阿里云要求的 RFC3986 编码。"""
    return (urllib.parse.quote(str(s), safe="")
            .replace("+", "%20").replace("*", "%2A").replace("%7E", "~"))


def _aliyun_send(cfg, phone, code):
    params = {
        "AccessKeyId": cfg["access_key"],
        "Action": "SendSms",
        "Format": "JSON",
        "PhoneNumbers": phone,
        "RegionId": cfg["region"] or "cn-hangzhou",
        "SignName": cfg["sign_name"],
        "SignatureMethod": "HMAC-SHA1",
        "SignatureNonce": str(uuid.uuid4()),
        "SignatureVersion": "1.0",
        "TemplateCode": cfg["template_code"],
        "TemplateParam": json.dumps({"code": code}, ensure_ascii=False),
        "Timestamp": datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
        "Version": "2017-05-25",
    }
    sorted_q = "&".join(f"{_pe(k)}={_pe(v)}" for k, v in sorted(params.items()))
    string_to_sign = "GET&%2F&" + _pe(sorted_q)
    sig = base64.b64encode(
        hmac.new((cfg["access_secret"] + "&").encode("utf-8"),
                 string_to_sign.encode("utf-8"), hashlib.sha1).digest()).decode()
    url = "https://dysmsapi.aliyuncs.com/?" + sorted_q + "&Signature=" + _pe(sig)
    try:
        j = requests.get(url, timeout=20).json()
    except Exception as e:
        return False, f"发送请求异常：{type(e).__name__}: {str(e)[:120]}"
    if str(j.get("Code")) == "OK":
        return True, "短信已发出"
    return False, f"{j.get('Code')}：{j.get('Message')}"


def _tencent_send(cfg, phone, code):
    host = "sms.tencentcloudapi.com"
    service, action, version = "sms", "SendSms", "2021-01-11"
    region = cfg["region"] or "ap-guangzhou"
    ts = int(time.time())
    date = datetime.utcfromtimestamp(ts).strftime("%Y-%m-%d")
    payload = json.dumps({
        "PhoneNumberSet": ["+86" + phone],
        "SmsSdkAppId": cfg["sdk_app_id"],
        "SignName": cfg["sign_name"],
        "TemplateId": cfg["template_code"],
        "TemplateParamSet": [code, str(CODE_TTL_MIN)],
    }, separators=(",", ":"))
    ct = "application/json; charset=utf-8"
    canonical = (f"POST\n/\n\ncontent-type:{ct}\nhost:{host}\n\ncontent-type;host\n"
                 + hashlib.sha256(payload.encode("utf-8")).hexdigest())
    scope = f"{date}/{service}/tc3_request"
    sts = (f"TC3-HMAC-SHA256\n{ts}\n{scope}\n"
           + hashlib.sha256(canonical.encode("utf-8")).hexdigest())
    k_date = hmac.new(("TC3" + cfg["access_secret"]).encode("utf-8"), date.encode(), hashlib.sha256).digest()
    k_svc = hmac.new(k_date, service.encode(), hashlib.sha256).digest()
    k_sign = hmac.new(k_svc, "tc3_request".encode(), hashlib.sha256).digest()
    signature = hmac.new(k_sign, sts.encode("utf-8"), hashlib.sha256).hexdigest()
    headers = {
        "Authorization": (f"TC3-HMAC-SHA256 Credential={cfg['access_key']}/{scope}, "
                          f"SignedHeaders=content-type;host, Signature={signature}"),
        "Content-Type": ct,
        "Host": host,
        "X-TC-Action": action,
        "X-TC-Version": version,
        "X-TC-Timestamp": str(ts),
        "X-TC-Region": region,
    }
    try:
        j = requests.post(f"https://{host}/", headers=headers,
                          data=payload.encode("utf-8"), timeout=20).json().get("Response", {})
    except Exception as e:
        return False, f"发送请求异常：{type(e).__name__}: {str(e)[:120]}"
    st_set = j.get("SendStatusSet") or []
    if st_set and str(st_set[0].get("Code")).lower() == "ok":
        return True, "短信已发出"
    err = j.get("Error") or {}
    return False, f"{err.get('Code')}：{err.get('Message') or st_set}"


def issue_sms_code(phone):
    """生成并落库验证码。返回 (code, err)；err 非空表示被频控拦住，未生成。"""
    conn = db_conn()
    c = conn.cursor()
    last = c.execute("SELECT created_at FROM sms_code WHERE phone=? ORDER BY id DESC LIMIT 1",
                     (phone,)).fetchone()
    if last and last[0]:
        try:
            gap = (datetime.now() - datetime.strptime(last[0], "%Y-%m-%d %H:%M:%S")).total_seconds()
            if 0 <= gap < CODE_RESEND_SEC:
                conn.close()
                return "", f"发送太频繁，请 {int(CODE_RESEND_SEC - gap)} 秒后再试"
        except Exception:
            pass
    code = f"{secrets.randbelow(1000000):06d}"
    now = datetime.now()
    c.execute("INSERT INTO sms_code (phone, code, expire_at, used, tries, created_at) VALUES (?,?,?,0,0,?)",
              (phone, code, (now + timedelta(minutes=CODE_TTL_MIN)).strftime("%Y-%m-%d %H:%M:%S"),
               now.strftime("%Y-%m-%d %H:%M:%S")))
    conn.commit()
    conn.close()
    return code, ""


def send_sms_code(phone, code) -> dict:
    """按当前配置发送验证码，返回 {ok, msg, shown}；shown=True 表示验证码需显示在页面。"""
    cfg = get_sms_config()
    provider = cfg["provider"] or SMS_PROVIDERS[0]
    if provider == SMS_PROVIDERS[0]:
        return {"ok": True, "msg": "本地模拟模式：验证码直接显示在页面上，不真正发短信", "shown": True}
    if provider == "阿里云短信":
        if not (cfg["access_key"] and cfg["access_secret"] and cfg["sign_name"] and cfg["template_code"]):
            return {"ok": False, "msg": "阿里云短信参数没填全（AccessKeyId / Secret / 签名 / 模板 CODE）", "shown": True}
        ok, msg = _aliyun_send(cfg, phone, code)
        return {"ok": ok, "msg": msg, "shown": not ok}
    if provider == "腾讯云短信":
        if not (cfg["access_key"] and cfg["access_secret"] and cfg["sign_name"]
                and cfg["template_code"] and cfg["sdk_app_id"]):
            return {"ok": False, "msg": "腾讯云短信参数没填全（SecretId / SecretKey / 签名 / 模板 ID / SmsSdkAppId）",
                    "shown": True}
        ok, msg = _tencent_send(cfg, phone, code)
        return {"ok": ok, "msg": msg, "shown": not ok}
    return {"ok": False, "msg": f"未知的短信服务商：{provider}", "shown": True}


def check_sms_code(phone, code):
    """校验验证码：5 分钟有效，最多错 5 次，用过即失效。"""
    conn = db_conn()
    c = conn.cursor()
    row = c.execute("""SELECT id, code, expire_at, tries FROM sms_code
                       WHERE phone=? AND used=0 ORDER BY id DESC LIMIT 1""", (phone,)).fetchone()
    if not row:
        conn.close()
        return False, "没有可用的验证码，请先点「发送验证码」"
    sid, real_code, expire_at, tries = row
    if int(tries or 0) >= 5:
        c.execute("UPDATE sms_code SET used=1 WHERE id=?", (sid,))
        conn.commit()
        conn.close()
        return False, "试错次数过多，请重新获取验证码"
    if expire_at:
        try:
            expired = datetime.now() > datetime.strptime(expire_at, "%Y-%m-%d %H:%M:%S")
        except (TypeError, ValueError):
            expired = True
        if expired:
            conn.close()
            return False, "验证码已过期，请重新获取"
    if str(code).strip() != str(real_code):
        new_tries = int(tries or 0) + 1
        c.execute("UPDATE sms_code SET tries=?, used=? WHERE id=?",
                  (new_tries, 1 if new_tries >= 5 else 0, sid))
        conn.commit()
        conn.close()
        return (False, "试错次数过多，请重新获取验证码"
                if new_tries >= 5 else "验证码不正确")
    c.execute("UPDATE sms_code SET used=1 WHERE id=?", (sid,))
    conn.commit()
    conn.close()
    return True, ""


def find_user_by_phone(phone):
    conn = db_conn()
    row = conn.execute("SELECT id, username FROM users WHERE phone=? LIMIT 1", (phone,)).fetchone()
    conn.close()
    return row


def login_user_by_id(user_id):
    conn = db_conn()
    conn.execute("UPDATE users SET login_at=?, phone_verified=1 WHERE id=?",
                 (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), int(user_id)))
    conn.commit()
    conn.close()


def register_user_by_phone(phone, total_quota=0, remark="手机号验证码注册"):
    """手机号首次登录即注册，返回 (新用户id, 用户名)。"""
    total_quota = int(total_quota or 0)
    if total_quota < 0:
        raise ValueError("用户总配额不能为负数")
    conn = db_conn()
    c = conn.cursor()
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    base = f"用户{phone[-4:]}"
    name, i = base, 1
    while c.execute("SELECT id FROM users WHERE username=?", (name,)).fetchone():
        i += 1
        name = f"{base}_{i}"
    c.execute("""INSERT INTO users (username, total_quota, remark, created_at, phone, phone_verified, login_at)
                 VALUES (?,?,?,?,?,1,?)""",
              (name, int(total_quota), remark, now, phone, now))
    new_id = c.lastrowid
    conn.commit()
    conn.close()
    return new_id, name


def add_agent(user_id, agent_name, platform, api_key, model, agent_quota, endpoint):
    require_user_access(user_id)
    platform = normalize_platform(platform)
    agent_quota = int(agent_quota or 0)
    if agent_quota < 0:
        raise ValueError("Agent 独立限额不能为负数")
    conn = db_conn()
    c = conn.cursor()
    enc_key = encrypt(api_key)
    c.execute('''INSERT INTO agents
        (user_id, agent_name, platform, api_key, model, agent_quota, endpoint, enabled)
        VALUES (?,?,?,?,?,?,?,1)''',
              (user_id, agent_name, platform, enc_key, model, agent_quota, endpoint))
    conn.commit()
    conn.close()


def get_agents(user_id=None):
    if get_app_mode() == "enterprise" and not is_enterprise_admin(
            st.session_state.get("login_user_id")):
        actor_id = int(st.session_state.get("login_user_id") or 0)
        if user_id is not None and int(user_id) != actor_id:
            raise PermissionError("企业成员只能查看自己的 Agent")
        user_id = actor_id
    sql = "SELECT * FROM agents"
    params = ()
    if user_id is not None:
        sql += " WHERE user_id = ?"
        params = (user_id,)
    return pd.read_sql(sql, db_conn(), params=params)


def set_agent_enabled(agent_id, enabled):
    require_agent_access(agent_id)
    conn = db_conn()
    c = conn.cursor()
    c.execute("UPDATE agents SET enabled = ? WHERE id = ?", (1 if enabled else 0, int(agent_id)))
    conn.commit()
    conn.close()


def delete_agent(agent_id):
    require_agent_access(agent_id)
    conn = db_conn()
    c = conn.cursor()
    c.execute("DELETE FROM agents WHERE id = ?", (int(agent_id),))
    conn.commit()
    conn.close()


def find_duplicate_agent_ids(user_id=None):
    """找同平台 + 同名 + 同模型的重复 Agent，每组只保留 id 最小的那条，返回该删除的 id 列表。"""
    conn = db_conn()
    c = conn.cursor()
    if user_id is None:
        rows = c.execute("SELECT id, agent_name, platform, model FROM agents ORDER BY id").fetchall()
    else:
        rows = c.execute("SELECT id, agent_name, platform, model FROM agents WHERE user_id=? ORDER BY id",
                         (int(user_id),)).fetchall()
    conn.close()
    keep, drop = {}, []
    for aid, nm, plat, model in rows:
        key = (str(nm or ""), str(plat or ""), str(model or ""))
        if key in keep:
            drop.append(int(aid))
        else:
            keep[key] = int(aid)
    return drop


def find_non_chat_agent_ids(user_id=None):
    """找出模型属于图像/视频/3D/嵌入类的 Agent（这类塞进对话接口必报错）。"""
    conn = db_conn()
    c = conn.cursor()
    if user_id is None:
        rows = c.execute("SELECT id, model FROM agents").fetchall()
    else:
        rows = c.execute("SELECT id, model FROM agents WHERE user_id=?", (int(user_id),)).fetchall()
    conn.close()
    return [int(aid) for aid, model in rows if not can_chat(str(model or ""))]


def delete_agents_by_ids(ids):
    ids = [int(i) for i in ids]
    if not ids:
        return 0
    for agent_id in ids:
        require_agent_access(agent_id)
    conn = db_conn()
    c = conn.cursor()
    c.executemany("DELETE FROM agents WHERE id = ?", [(i,) for i in ids])
    n = c.rowcount
    conn.commit()
    conn.close()
    return len(ids)


# ---------- 从电脑导入 Agent ----------
# 支持的列名（中英文都认，大小写/空格不敏感）
AGENT_COL_ALIASES = {
    "agent_name": ("agent_name", "agent", "名称", "agent名称", "名字", "agent 名称"),
    "platform": ("platform", "平台", "平台名称"),
    "api_key": ("api_key", "apikey", "key", "密钥", "api key", "秘钥"),
    "model": ("model", "模型", "模型名称"),
    "agent_quota": ("agent_quota", "限额", "独立限额", "配额"),
    "endpoint": ("endpoint", "接口地址", "地址", "url"),
    "username": ("username", "用户", "归属用户", "用户名"),
}

AGENT_TEMPLATE_ROWS = [
    {"agent_name": "DeepSeek主力", "platform": "DeepSeek", "api_key": "sk-你的密钥",
     "model": "deepseek-chat", "agent_quota": 0, "endpoint": "", "username": ""},
    {"agent_name": "智谱测试", "platform": "智谱", "api_key": "你的密钥",
     "model": "glm-4-flash", "agent_quota": 50000, "endpoint": "", "username": ""},
    {"agent_name": "豆包测试", "platform": "豆包（火山方舟）", "api_key": "你的方舟Key",
     "model": "doubao-seed-2-1-lite-260915", "agent_quota": 0, "endpoint": "", "username": ""},
]


def df_to_csv_bytes(df) -> bytes:
    """导出 CSV 用，统一返回带 BOM 的 UTF-8 字节，Excel 双击打开不乱码。
    （pandas 3 的 to_csv 不再支持 encoding 参数且返回 str，必须自己编码加 BOM）"""
    text = df.to_csv(index=False)
    if isinstance(text, bytes):
        return text if text.startswith(b"\xef\xbb\xbf") else b"\xef\xbb\xbf" + text
    return text.encode("utf-8-sig")


def df_to_xlsx_bytes(df) -> bytes:
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as writer:
        df.to_excel(writer, index=False, sheet_name="Sheet1")
    return buf.getvalue()


def agent_template_csv() -> bytes:
    df = pd.DataFrame(AGENT_TEMPLATE_ROWS)
    return df_to_csv_bytes(df)


def normalize_agent_columns(df: pd.DataFrame) -> pd.DataFrame:
    mapping = {}
    for target, aliases in AGENT_COL_ALIASES.items():
        alias_set = {a.replace(" ", "").lower() for a in aliases}
        for col in df.columns:
            if str(col).strip().replace(" ", "").lower() in alias_set:
                mapping[col] = target
                break
    return df.rename(columns=mapping)


def read_agent_file(data: bytes, filename: str) -> pd.DataFrame:
    """把电脑上选中的文件解析成 DataFrame。CSV 自动试 UTF-8 / GBK。"""
    low = (filename or "").lower()
    if low.endswith(".csv") or low.endswith(".txt"):
        last_err = None
        for enc in ("utf-8-sig", "gbk", "utf-8"):
            try:
                return pd.read_csv(io.BytesIO(data), encoding=enc)
            except Exception as e:
                last_err = e
        raise ValueError(f"CSV 编码无法识别（已试 utf-8-sig / gbk / utf-8）：{last_err}")
    if low.endswith(".json"):
        obj = json.loads(data.decode("utf-8-sig"))
        if isinstance(obj, dict):
            obj = obj.get("agents") or obj.get("data") or [obj]
        if not isinstance(obj, list):
            raise ValueError("JSON 顶层须为数组，或含 agents / data 数组的对象")
        return pd.DataFrame(obj)
    if low.endswith((".xlsx", ".xlsm", ".xls")):
        try:
            return pd.read_excel(io.BytesIO(data))
        except ImportError as e:
            raise ValueError(f"缺少 Excel 解析依赖，请执行 pip install openpyxl（{e}）")
    raise ValueError("只支持 .csv / .json / .xlsx / .xls 文件")


def cell_str(v) -> str:
    """把表格单元格安全转成字符串：空值 / NaN / 'nan' / 'None' 统一成空串。"""
    if v is None:
        return ""
    try:
        if pd.isna(v):
            return ""
    except (TypeError, ValueError):
        pass
    s = str(v).strip()
    if s.lower() in ("nan", "none", "null", "nat"):
        return ""
    if s.endswith(".0"):  # 数字型 ID 被读成 1.0
        s = s[:-2] if s[:-2].isdigit() else s
    return s


def mask_key(k: str) -> str:
    k = str(k or "")
    if len(k) <= 8:
        return "****"
    return f"{k[:4]}****{k[-4:]}"


def validate_agent_rows(df: pd.DataFrame, default_user_id: int, users_df: pd.DataFrame):
    """只做校验，不写库。返回 (预览 DataFrame, 错误列表, 可导入条数)。"""
    df = normalize_agent_columns(df.copy())
    missing = [c for c in ("agent_name", "platform", "api_key", "model") if c not in df.columns]
    if missing:
        raise ValueError(f"缺少必需列：{missing}。模板列应为：{', '.join(AGENT_COL_ALIASES.keys())}"
                         f"（也认中文列名，如 名称/平台/密钥/模型）")

    rows, errors = [], []
    valid = 0
    for idx, row in df.iterrows():
        lineno = idx + 2  # 表头占第 1 行
        name = cell_str(row.get("agent_name", ""))
        key = cell_str(row.get("api_key", ""))
        model = cell_str(row.get("model", ""))
        platform = normalize_platform(cell_str(row.get("platform", "")))
        endpoint = cell_str(row.get("endpoint", ""))
        uname = cell_str(row.get("username", ""))
        try:
            quota = int(float(row.get("agent_quota", 0) or 0))
        except Exception:
            quota = 0

        status = "可导入"
        if not name or not key or not model:
            status = "跳过：名称/密钥/模型有空值"
        elif quota < 0:
            status = "跳过：独立限额不能为负数"
        elif not platform:
            status = "跳过：缺少平台"
        elif platform not in PLATFORM_ADAPTER:
            status = f"跳过：平台「{platform}」不支持（可用：{'、'.join(PLATFORM_ADAPTER)}）"
        else:
            if not endpoint:
                endpoint = PLATFORM_ADAPTER[platform]["chat_url"] or ""
            if not endpoint:
                status = "跳过：该平台无默认接口地址，需在表中填 endpoint"

        uid, uname_final = int(default_user_id), None
        if status == "可导入" and uname:
            match = users_df[users_df["username"].astype(str).str.strip() == uname]
            if match.empty:
                status = f"跳过：用户「{uname}」不存在"
            else:
                uid = int(match.iloc[0]["id"])
                uname_final = uname
        if status == "可导入" and uname_final is None:
            uname_final = str(users_df[users_df["id"] == uid].iloc[0]["username"])

        if status == "可导入":
            valid += 1
        else:
            errors.append(f"第 {lineno} 行：{status}")
        rows.append({
            "行号": lineno,
            "agent_name": name,
            "platform": platform,
            "model": model,
            "api_key（掩码）": mask_key(key),
            "agent_quota": quota,
            "endpoint": endpoint,
            "归属用户": uname_final or "",
            "校验结果": status,
            "_user_id": uid,
            "_api_key_plain": key,
        })
    return pd.DataFrame(rows), errors, valid


def import_agent_rows(preview_df: pd.DataFrame) -> int:
    """把校验通过的行真正写库（密钥加密存储）。"""
    imported = 0
    for _, row in preview_df.iterrows():
        if row["校验结果"] != "可导入":
            continue
        add_agent(int(row["_user_id"]), row["agent_name"], row["platform"],
                  row["_api_key_plain"], row["model"], int(row["agent_quota"]), row["endpoint"])
        imported += 1
    return imported


def sum_user_used(user_id):
    require_user_access(user_id)
    df = pd.read_sql(
        """SELECT SUM(COALESCE(equivalent_prompt_tokens, prompt_tokens, 0)
                    + COALESCE(equivalent_completion_tokens, completion_tokens, 0)) AS used
           FROM token_records WHERE user_id = ?""",
        db_conn(), params=(int(user_id),))
    return int(df.iloc[0]["used"] or 0)


def sum_agent_used(agent_id):
    require_agent_access(agent_id)
    df = pd.read_sql(
        """SELECT SUM(COALESCE(equivalent_prompt_tokens, prompt_tokens, 0)
                    + COALESCE(equivalent_completion_tokens, completion_tokens, 0)) AS used
           FROM token_records WHERE agent_id = ?""",
        db_conn(), params=(int(agent_id),))
    return int(df.iloc[0]["used"] or 0)


def get_token_multiplier(platform, model):
    platform = normalize_platform(platform)
    df = get_price_table()
    row = df[(df["platform"] == platform) & (df["model"] == model)]
    value = row.iloc[0]["token_multiplier"] if not row.empty else 1.0
    return float(value) if pd.notna(value) else 1.0


def equivalent_token_count(tokens, multiplier):
    multiplier = float(multiplier)
    if not math.isfinite(multiplier) or multiplier <= 0:
        raise ValueError("Token 折算倍率必须是大于 0 的有限数字")
    equivalent = max(0, int(tokens or 0)) * multiplier
    if not math.isfinite(equivalent):
        raise ValueError("Token 折算结果超出可用范围")
    return int(math.ceil(equivalent))


def insert_record(agent_id, user_id, prompt_tokens, completion_tokens, cost, status, prompt, response,
                  equivalent_prompt_tokens=None, equivalent_completion_tokens=None):
    require_user_access(user_id)
    require_agent_access(agent_id)
    conn = db_conn()
    c = conn.cursor()
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if equivalent_prompt_tokens is None:
        equivalent_prompt_tokens = prompt_tokens
    if equivalent_completion_tokens is None:
        equivalent_completion_tokens = completion_tokens
    c.execute('''INSERT INTO token_records
        (agent_id, user_id, prompt_tokens, completion_tokens, call_time, cost, status, prompt, response,
         equivalent_prompt_tokens, equivalent_completion_tokens)
        VALUES (?,?,?,?,?,?,?,?,?,?,?)''',
              (agent_id, user_id, prompt_tokens, completion_tokens, now, cost, status, prompt, response,
               equivalent_prompt_tokens, equivalent_completion_tokens))
    conn.commit()
    conn.close()


def get_user_agent_summary(user_id, start_date=None, end_date=None):
    require_user_access(user_id)
    sql = '''
    SELECT a.agent_name, a.platform, a.model,
           SUM(r.prompt_tokens) AS prompt_sum,
           SUM(r.completion_tokens) AS completion_sum,
           SUM(r.prompt_tokens + r.completion_tokens) AS total_token,
           SUM(COALESCE(r.equivalent_prompt_tokens, r.prompt_tokens, 0)) AS equivalent_prompt_sum,
           SUM(COALESCE(r.equivalent_completion_tokens, r.completion_tokens, 0)) AS equivalent_completion_sum,
           SUM(COALESCE(r.equivalent_prompt_tokens, r.prompt_tokens, 0)
             + COALESCE(r.equivalent_completion_tokens, r.completion_tokens, 0)) AS equivalent_total_token,
           SUM(r.cost) AS total_cost
    FROM token_records r
    LEFT JOIN agents a ON r.agent_id = a.id
    WHERE r.user_id = ?
    '''
    params = [user_id]
    if start_date and end_date:
        sql += " AND DATE(r.call_time) BETWEEN ? AND ?"
        params += [start_date, end_date]
    sql += " GROUP BY a.agent_name, a.platform, a.model"
    return pd.read_sql(sql, db_conn(), params=params)


def get_records_by_user(user_id, start_date=None, end_date=None):
    require_user_access(user_id)
    sql = """SELECT *,
                    COALESCE(equivalent_prompt_tokens, prompt_tokens, 0)
                    + COALESCE(equivalent_completion_tokens, completion_tokens, 0)
                    AS equivalent_total_tokens
             FROM token_records WHERE user_id = ?"""
    params = [user_id]
    if start_date and end_date:
        sql += " AND DATE(call_time) BETWEEN ? AND ?"
        params += [start_date, end_date]
    return pd.read_sql(sql, db_conn(), params=params)


def get_price_table():
    return pd.read_sql("SELECT * FROM price_table", db_conn())


def update_price(platform, model, pin, pout, token_multiplier=None):
    require_enterprise_admin()
    platform = normalize_platform(platform)
    pin = float(pin)
    pout = float(pout)
    if pin < 0 or pout < 0:
        raise ValueError("模型单价不能为负数")
    if token_multiplier is None:
        token_multiplier = get_token_multiplier(platform, model)
    else:
        token_multiplier = float(token_multiplier)
    if not math.isfinite(token_multiplier) or token_multiplier <= 0:
        raise ValueError("Token 折算倍率必须是大于 0 的有限数字")
    conn = db_conn()
    c = conn.cursor()
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    c.execute('''UPDATE price_table
                 SET price_input=?, price_output=?, token_multiplier=?, update_at=?
                 WHERE platform=? AND model=?''',
              (pin, pout, token_multiplier, now, platform, model))
    conn.commit()
    conn.close()


def ensure_price_row(platform, model, pin=0.0, pout=0.0, token_multiplier=1.0):
    require_enterprise_admin()
    """为还没登记单价的新模型补一条 0 元记录，避免调用时算不出费用。返回是否新建。"""
    platform = normalize_platform(platform)
    pin = float(pin)
    pout = float(pout)
    if pin < 0 or pout < 0:
        raise ValueError("模型单价不能为负数")
    token_multiplier = float(token_multiplier)
    if not math.isfinite(token_multiplier) or token_multiplier <= 0:
        raise ValueError("Token 折算倍率必须是大于 0 的有限数字")
    df = get_price_table()
    if not df[(df["platform"] == platform) & (df["model"] == model)].empty:
        return False
    conn = db_conn()
    c = conn.cursor()
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    c.execute('''INSERT INTO price_table
                 (platform, model, price_input, price_output, token_multiplier, update_at)
                 VALUES (?,?,?,?,?,?)''',
              (platform, model, pin, pout, token_multiplier, now))
    conn.commit()
    conn.close()
    return True


def calc_cost(platform, model, prompt_tokens, completion_tokens):
    platform = normalize_platform(platform)
    df = get_price_table()
    row = df[(df["platform"] == platform) & (df["model"] == model)]
    if row.empty:
        return None
    r = row.iloc[0]
    cost_in = prompt_tokens * r["price_input"] / 1000
    cost_out = completion_tokens * r["price_output"] / 1000
    return cost_in + cost_out


def save_bill_snapshot(platform, api_key_hash, balance, raw):
    conn = db_conn()
    c = conn.cursor()
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    today = datetime.now().strftime("%Y-%m-%d")
    c.execute('''INSERT INTO platform_bill_cache
        (platform, api_key_hash, bill_date, raw_json, fetch_time, balance)
        VALUES (?,?,?,?,?,?)''', (platform, api_key_hash, today, str(raw), now, balance))
    conn.commit()
    conn.close()


# ========== 对话调用 + 配额拦截 ==========
PLATFORM_ERROR_HINTS = {
    "ModelNotOpen": "这个模型你账号还没开通，调不了。去火山方舟控制台 → 模型广场/开通管理，"
                    "找到该模型点『开通』（部分模型要申请或付费），开通后再调。",
    "ModelNotFound": "模型 ID 不存在或写错了。建议用【Agent 管理 → 方式二】从平台拉取模型列表，让程序把 ID 带出来。",
    "AuthenticationError": "API Key 无效、已过期或格式不对。",
    "InvalidParameter": "参数不合法。最常见的原因是这个模型不支持文字对话接口"
                        "（图像/视频/嵌入/3D 模型不能走 chat），或者消息格式不对。",
    "QuotaExceeded": "额度不足或已用尽，稍后再试或去控制台充值/提升配额。",
    "RateLimitExceeded": "触发限流，等 1 分钟再试。",
    "AccessDenied": "这把 Key 没有调用该模型的权限。",
    "InputLengthExceed": "输入太长了，超过了模型上下文上限，拆短一点再发。",
}


def parse_platform_error(status, text):
    """把平台错误体解析成 错误码 + 中文可执行建议 + 平台原话。"""
    code, message = "", ""
    try:
        j = json.loads(text)
        err = j.get("error") if isinstance(j, dict) else None
        if isinstance(err, dict):
            code = str(err.get("code") or err.get("type") or "")
            message = str(err.get("message") or "")
        elif isinstance(j, dict):
            code = str(j.get("code") or "")
            message = str(j.get("message") or "")
    except Exception:
        message = (text or "")[:300]
    hint = ""
    raw_low = (text or "").lower()
    for k, h in PLATFORM_ERROR_HINTS.items():
        if code.lower() == k.lower() or k.lower() in raw_low:
            hint = h
            break
    if not hint:
        if status == 400:
            hint = "请求被拒：模型不支持该接口、模型名不对，或参数格式有问题。"
        elif status == 401:
            hint = "鉴权失败：Key 无效或格式不对。"
        elif status == 403:
            hint = "无权限：Key 未开通该模型，或项目未绑定该模型。"
        elif status == 404:
            hint = "接口或模型不存在。"
        elif status == 429:
            hint = "触发限流，稍后重试。"
        elif status and status >= 500:
            hint = "平台服务端异常，稍后重试。"
    return {"code": code, "message": message, "hint": hint}



def call_agent(agent_row, prompt: str):
    """agent_row: 来自 agents 表的一行（dict/Series）。用户总配额从 users 表实时读取。"""
    user_id = int(agent_row["user_id"])
    agent_id = int(agent_row["id"])
    agent_quota = int(agent_row["agent_quota"] or 0)
    platform = agent_row["platform"]
    model = agent_row["model"]

    # 停用的 Agent 不允许调用
    if isinstance(agent_row, dict):
        enabled_val = agent_row.get("enabled", 1)
    else:
        enabled_val = agent_row["enabled"] if "enabled" in agent_row.index else 1
    if int(enabled_val or 0) == 0:
        return {"ok": False, "msg": "该 Agent 已停用，请先在【Agent 管理】中启用", "usage": None, "cost": 0}

    # 【修复】原版从 agents 行里取 total_quota，agents 表并无该字段 → 恒取到 0 → 所有调用被误拦截
    user_row = get_user_by_id(user_id)
    if user_row is None:
        return {"ok": False, "msg": "Agent 未绑定有效用户", "usage": None, "cost": 0}
    user_total_quota = int(user_row["total_quota"] or 0)

    user_used = sum_user_used(user_id)
    agent_used = sum_agent_used(agent_id)

    if user_total_quota > 0 and user_used >= user_total_quota:
        return {"ok": False, "msg": "用户总配额已耗尽，拦截调用",
                "usage": None, "cost": 0}
    if agent_quota > 0 and agent_used >= agent_quota:
        return {"ok": False, "msg": "该 Agent 独立配额耗尽，拦截调用",
                "usage": None, "cost": 0}

    # 演示模式：不请求任何平台，本地生成一条回复，用来先把流程跑通
    if str(platform).startswith("演示"):
        text = (prompt or "").strip()
        body = (f"【演示回复】你说的是：{text[:200]}\n\n"
                "这一条是本地模拟生成的，没有真正调用大模型，不会扣平台账户的钱；"
                "台账里记的是模拟费用，只是为了让你看到计费是怎么算的。\n"
                "等你在平台控制台拿到 API Key，把 Agent 的平台换成真实平台，"
                "调用流程、配额校验、计费记账和这里完全一样。")
        pt = max(1, len(text) // 2)
        ct = max(1, len(body) // 2)
        cost = calc_cost(platform, model, pt, ct) or 0.0
        return {"ok": True, "msg": body,
                "usage": {"prompt_tokens": pt, "completion_tokens": ct},
                "cost": cost, "raw": {"demo": True}}

    api_key = decrypt(agent_row["api_key"])
    if api_key == "***解密失败***":
        return {"ok": False, "msg": "API Key 解密失败，请确认加密密钥文件未丢失或更换",
                "usage": None, "cost": 0}
    url = agent_row["endpoint"]
    if not url:
        return {"ok": False, "msg": "未配置接口地址", "usage": None, "cost": 0}

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "stream": False,
    }
    try:
        resp = requests.post(url, headers=headers, json=payload, timeout=90)
        if resp.status_code == 200:
            j = resp.json()
            usage = j.get("usage") or {}
            try:
                pt = max(0, int(float(usage.get("prompt_tokens", 0) or 0)))
                ct = max(0, int(float(usage.get("completion_tokens", 0) or 0)))
            except (TypeError, ValueError):
                pt, ct = 0, 0
            cost = calc_cost(platform, model, pt, ct)
            notes = []
            if cost is None:
                cost = 0.0
                notes.append("该 model 未在单价表中，费用按 0 记账，请先补录单价")
            body = ""
            try:
                body = j["choices"][0]["message"].get("content") or ""
            except Exception:
                body = ""
            if not body:
                body = "（平台返回 200 但没拿到文本内容，点下面的原始返回看看结构）"
                notes.append("返回结构里没有 choices[0].message.content，可能这个模型不是文字对话模型")
            msg = body + ("\n\n（提示：" + "；".join(notes) + "）" if notes else "")
            return {"ok": True, "msg": msg,
                    "usage": {"prompt_tokens": pt, "completion_tokens": ct},
                    "cost": cost, "raw": j}
        err = parse_platform_error(resp.status_code, resp.text)
        msg = f"平台返回错误（HTTP {resp.status_code}）"
        if err["code"]:
            msg += f" · {err['code']}"
        if err["hint"]:
            msg += f"\n\n👉 处理办法：{err['hint']}"
        if err["message"]:
            msg += f"\n\n平台原话：{err['message'][:300]}"
        return {"ok": False, "msg": msg, "usage": None, "cost": 0, "raw": (resp.text or "")[:600]}
    except requests.exceptions.Timeout:
        return {"ok": False, "msg": "请求超时（90 秒），网络慢或被代理拦了", "usage": None, "cost": 0}
    except Exception as e:
        return {"ok": False, "msg": f"请求异常：{type(e).__name__}: {str(e)[:200]}",
                "usage": None, "cost": 0}


# ========== 从平台拉取模型列表 ==========
NON_CHAT_KEYWORDS = ("seedance", "seedream", "seed3d", "hitem3d", "hyper3d",
                     "embedding", "-audio", "audio-", "images", "vision-gen")


def can_chat(model, domain=""):
    """判断一个模型能不能用于文字对话（chat/completions）。
    图像、视频、3D、音频、嵌入类模型都只能走各自专用接口，塞进对话接口一定报错。"""
    m = str(model or "").lower()
    d = str(domain or "").lower()
    for bad in ("image", "video", "3d", "audio", "embedding"):
        if bad in d:
            return False
    for kw in NON_CHAT_KEYWORDS:
        if kw in m:
            return False
    return True


def parse_models_payload(platform, payload):
    """把各平台 /models 的返回解析成统一结构（三家都是 OpenAI 兼容风格 data[]）。"""
    items = []
    if isinstance(payload, dict):
        for key in ("data", "models", "Data", "result", "items"):
            v = payload.get(key)
            if isinstance(v, list):
                items = v
                break
            if isinstance(v, dict):
                items = [v]
                break
    elif isinstance(payload, list):
        items = payload
    out = []
    for it in items:
        if not isinstance(it, dict):
            continue
        mid = (it.get("id") or it.get("model") or it.get("ModelId")
               or it.get("model_id") or it.get("name"))
        if not mid:
            continue
        out.append({
            "模型ID": str(mid),
            "展示名": str(it.get("name") or it.get("DisplayName") or it.get("display_name") or ""),
            "领域/归属": str(it.get("domain") or it.get("Domain") or it.get("owned_by") or ""),
        })
    return out


def clean_api_key(k) -> str:
    """清洗粘贴来的 Key：去空格/换行/引号，去掉误带的 'Bearer ' 前缀和 'Authorization:' 标签。"""
    s = str(k or "").strip()
    for q in ('"', "'", "“", "”", "‘", "’"):
        s = s.replace(q, "")
    s = s.replace("\r", "").replace("\n", "").replace("\t", "")
    low = s.lower()
    if low.startswith("authorization:"):
        s = s[len("authorization:"):].strip()
        low = s.lower()
    if low.startswith("bearer"):
        s = s[len("bearer"):]
    return s.replace(" ", "").strip()


def explain_http_error(code, text) -> str:
    """把平台返回的 HTTP 错误翻译成能照着做的中文建议。"""
    t = (text or "").lower()
    if code == 401:
        return ("Key 无效或已过期（也可能是粘贴时多了空格/引号/Bearer 前缀）。"
                "请到平台控制台重新复制完整 Key 再试。")
    if code == 402:
        return "账户余额不足或未开通该服务。"
    if code == 403:
        return ("Key 有效但没有权限：常见原因是该 Key 未开通/未绑定模型服务、项目未创建、"
                "或 Key 被限制了调用范围内的 IP。")
    if code == 404:
        return ("接口路径不存在：该账号/该版本网关不开放模型列表接口。"
                "请改用下面的「手动粘贴模型列表」。")
    if code == 429:
        return "触发平台限流，等 1 分钟再试。"
    if code and code >= 500:
        return "平台服务端异常（不是你的问题），稍后重试。"
    if "authentication" in t or "unauthor" in t or "invalid" in t:
        return "鉴权失败：Key 无效或格式不对。"
    return "请核对：平台是否选对、Key 是否属于该平台、账号是否有权限。"


def parse_manual_models(text):
    """兜底方案：手动粘贴的模型列表。支持贴 JSON，也支持每行一个模型 ID。"""
    raw = str(text or "").strip()
    if not raw:
        return []
    if raw.startswith("{") or raw.startswith("["):
        try:
            return parse_models_payload("manual", json.loads(raw))
        except Exception:
            pass
    out, seen = [], set()
    for line in raw.splitlines():
        line = line.strip().strip('"').strip("'").strip(",")
        if not line or line.lower() in ("model", "模型", "模型id"):
            continue
        # 形如 "模型ID,展示名" 时只取第一段
        mid = line.split(",")[0].split("\t")[0].strip()
        if mid and mid not in seen:
            seen.add(mid)
            out.append({"模型ID": mid, "展示名": "", "领域/归属": "手动录入"})
    return out


def fetch_platform_models(platform, api_key):
    """调用平台的模型列表接口，拿到该 Key 可用模型；失败时给出可执行的排查建议。"""
    plat = normalize_platform(platform)
    info = PLATFORM_ADAPTER.get(plat, {})
    url = info.get("models_url")
    if not url:
        return {"ok": False, "msg": f"{platform} 暂未接入模型列表接口，请用「手动粘贴模型列表」或手工填写模型名",
                "models": [], "detail": ""}
    key = clean_api_key(api_key)
    if not key:
        return {"ok": False, "msg": "请先填入该平台的 API Key", "models": [], "detail": ""}
    try:
        resp = requests.get(url,
                            headers={"Authorization": f"{info.get('auth_prefix', 'Bearer ')}{key}",
                                     "Content-Type": "application/json"},
                            timeout=40)
        body = resp.text or ""
        if resp.status_code == 200:
            try:
                payload = resp.json()
            except Exception:
                return {"ok": False, "msg": "接口返回 200 但不是 JSON，可能被网关/代理拦截了",
                        "models": [], "detail": body[:500]}
            models = parse_models_payload(plat, payload)
            if not models:
                return {"ok": False,
                        "msg": "接口通了但没解析到模型（返回结构不认识），可点「手动粘贴模型列表」",
                        "models": [], "detail": str(payload)[:500]}
            return {"ok": True, "models": models, "raw": payload, "detail": body[:500]}
        return {"ok": False,
                "msg": f"HTTP {resp.status_code} · {explain_http_error(resp.status_code, body)}",
                "models": [], "detail": body[:500]}
    except requests.exceptions.Timeout:
        return {"ok": False, "msg": "请求超时（40 秒）：网络慢或被防火墙/代理拦了，可改用「手动粘贴模型列表」",
                "models": [], "detail": ""}
    except requests.exceptions.SSLError as e:
        return {"ok": False, "msg": f"SSL 握手失败：通常是公司代理/证书拦截（{e}）", "models": [], "detail": ""}
    except requests.exceptions.ConnectionError as e:
        return {"ok": False, "msg": f"连不上平台域名（检查网络/代理/DNS）：{str(e)[:120]}",
                "models": [], "detail": ""}
    except Exception as e:
        return {"ok": False, "msg": f"请求异常：{type(e).__name__}: {str(e)[:150]}",
                "models": [], "detail": ""}


# ========== 账单拉取 & 解析 ==========
def fetch_platform_bill(platform, api_key):
    platform = normalize_platform(platform)
    info = PLATFORM_ADAPTER.get(platform, {})
    bill_url = info.get("bill_url")
    if not bill_url:
        return {"ok": False, "msg": f"{platform} 暂未接入账单接口"}
    key = clean_api_key(api_key)
    if not key:
        return {"ok": False, "msg": "API Key 不能为空"}
    headers = {"Authorization": f"Bearer {key}"}
    try:
        resp = requests.get(bill_url, headers=headers, timeout=30)
        if resp.ok:
            return {"ok": True, "data": resp.json()}
        return {"ok": False, "msg": f"账单接口返回：{resp.text}"}
    except Exception as e:
        return {"ok": False, "msg": str(e)}


def parse_bill_balance(platform, raw):
    if not isinstance(raw, dict):
        return {"balance": None, "currency": ""}
    if platform == "DeepSeek":
        info = raw.get("balance_infos") or []
        if info:
            item = info[0]
            value = item.get("total_balance", item.get("available_balance", 0))
            try:
                balance = float(value or 0)
            except (TypeError, ValueError):
                balance = None
            return {"balance": balance, "currency": item.get("currency", "")}
        try:
            balance = float(raw.get("balance", 0) or 0)
        except (TypeError, ValueError):
            balance = None
        return {"balance": balance, "currency": raw.get("currency", "")}
    return {"balance": None, "currency": ""}


# ========== 界面 ==========
# ========== 界面 ==========
def flash(msg, kind="success"):
    """把提示存起来，等 rerun 之后再显示（rerun 会清掉当场渲染的提示）。"""
    st.session_state["flash_msg"] = (kind, msg)


def render_enterprise_login():
    st.subheader("企业版手机号登录")
    st.caption("企业版要求手机号验证码登录；新手机号会注册为普通成员。")
    phone_raw = st.text_input("手机号", placeholder="11 位大陆手机号", key="enterprise_login_phone")
    phone = normalize_phone(phone_raw)
    if phone_raw and not phone:
        st.warning("手机号格式不正确")
    if st.button("发送验证码", disabled=not phone, key="enterprise_send_code"):
        code, error = issue_sms_code(phone)
        if error:
            st.error(error)
        else:
            result = send_sms_code(phone, code)
            st.session_state["enterprise_sms_notice"] = (bool(result["ok"]), result["msg"])
            st.session_state["enterprise_sms_shown"] = code if result.get("shown") else ""
    notice = st.session_state.get("enterprise_sms_notice")
    if notice:
        (st.success if notice[0] else st.error)(notice[1])
    shown_code = st.session_state.get("enterprise_sms_shown")
    if shown_code:
        st.info(f"本地验证码：**{shown_code}**")
    code_input = st.text_input("验证码", max_chars=6, key="enterprise_login_code")
    if st.button("验证并登录 / 注册", key="enterprise_login_submit"):
        if not phone or not code_input.strip():
            st.error("请填写有效手机号和验证码")
            return
        valid, error = check_sms_code(phone, code_input.strip())
        if not valid:
            st.error(error)
            return
        existing = find_user_by_phone(phone)
        if existing:
            user_id, username = int(existing[0]), existing[1]
            login_user_by_id(user_id)
        else:
            user_id, username = register_user_by_phone(phone)
        st.session_state["login_user_id"] = user_id
        st.session_state.pop("enterprise_sms_notice", None)
        st.session_state.pop("enterprise_sms_shown", None)
        flash(f"登录成功：{username}（{mask_phone(phone)}）")
        st.rerun()


# 平台名迁移（在 db_conn 已定义之后执行）
MIGRATED_PLATFORM_ROWS = migrate_platform_names()

APP_ICON_FILE = os.path.join(BASE_DIR, "app_icon.svg")
st.set_page_config(page_title="Token 管家 V2-B2 多平台版",
                   page_icon=APP_ICON_FILE, layout="wide")
st.markdown("""
<style>
:root {
    --app-ink: #172b4d;
    --app-blue: #2563eb;
    --app-surface: rgba(255, 255, 255, 0.88);
}
.stApp {
    background: linear-gradient(135deg, #eef4ff 0%, #f7f9fc 52%, #edf7ff 100%);
    color: var(--app-ink);
}
[data-testid="stHeader"] {
    background: rgba(247, 249, 252, 0.78);
}
[data-testid="stMain"] {
    background: transparent;
}
[data-testid="stVerticalBlock"] > [data-testid="stElementContainer"] {
    color: var(--app-ink);
}
[data-testid="stTabs"] button[aria-selected="true"] {
    color: var(--app-blue);
    border-bottom-color: var(--app-blue);
}
div.stButton > button,
div.stDownloadButton > button {
    border-radius: 0.65rem;
    border-color: #c9d8f3;
}
div.stButton > button[kind="primary"] {
    background: linear-gradient(110deg, #2563eb, #5b62df);
    border-color: transparent;
    color: white;
}
[data-testid="stDataFrame"], [data-testid="stMetric"] {
    background: var(--app-surface);
    border-radius: 0.85rem;
}
</style>
""", unsafe_allow_html=True)
hero_icon, hero_title = st.columns([1, 15])
with hero_icon:
    st.image(APP_ICON_FILE, width=64)
with hero_title:
    st.title("多用户-Agent Token 管理系统")
    st.caption("V2-B2 · 豆包接入 · 实时定价与对账")

_flash_item = st.session_state.pop("flash_msg", None)
if _flash_item:
    _kind, _msg = _flash_item
    (st.warning if _kind == "warning" else st.success)(_msg)

APP_MODE = get_app_mode()
LOGIN_USER_ID = st.session_state.get("login_user_id")
CURRENT_USER = get_user_by_id(LOGIN_USER_ID) if LOGIN_USER_ID else None
if APP_MODE == "enterprise" and CURRENT_USER is None:
    st.session_state.pop("login_user_id", None)
    st.warning("企业版已启用，请先登录后再访问团队数据。")
    render_enterprise_login()
    st.stop()

ENTERPRISE_MODE = APP_MODE == "enterprise"
ENTERPRISE_ADMIN = is_enterprise_admin(LOGIN_USER_ID)
CAN_ADMINISTER = not ENTERPRISE_MODE or ENTERPRISE_ADMIN
SCOPED_USER_ID = int(LOGIN_USER_ID) if ENTERPRISE_MODE and not ENTERPRISE_ADMIN else None


tabs = st.tabs([
    "用户管理",
    "Agent 管理",
    "模型单价表（实时定价）",
    "发起调用",
    "用户消耗汇总查询",
    "流水导出",
    "平台账单 & 对账差值对比",
    "注册 / 登录（手机验证码）",
    "版本与权限设置",
])

with tabs[0]:
    st.subheader("新增用户")
    if ENTERPRISE_MODE and not ENTERPRISE_ADMIN:
        st.info("企业版成员只能查看自己的账号；用户增删与配额管理由企业管理员负责。")
    uname = st.text_input("用户名", disabled=not CAN_ADMINISTER)
    quota = st.number_input("分配总标准 Token 配额", min_value=0, value=200000,
                            disabled=not CAN_ADMINISTER)
    remark = st.text_input("备注", disabled=not CAN_ADMINISTER)
    st.caption("下面三项可选：填了手机号，该用户就能用手机号验证码登录；微信号 / QQ 号作为账号标识登记。")
    uc1, uc2, uc3 = st.columns(3)
    new_phone = uc1.text_input("手机号（可选）", key="nu_phone", disabled=not CAN_ADMINISTER)
    new_wx = uc2.text_input("微信号（可选）", key="nu_wx", disabled=not CAN_ADMINISTER)
    new_qq = uc3.text_input("QQ 号（可选）", key="nu_qq", disabled=not CAN_ADMINISTER)
    if st.button("添加用户", disabled=not CAN_ADMINISTER):
        if not uname.strip():
            st.error("用户名不能为空")
        else:
            nphone = normalize_phone(new_phone) if new_phone.strip() else ""
            if new_phone.strip() and not nphone:
                st.error("手机号格式不对，应为 11 位大陆手机号")
            else:
                try:
                    add_user(uname.strip(), int(quota), remark, nphone, new_wx, new_qq)
                    flash(f"用户添加成功{'（可用手机号验证码登录）' if nphone else ''}")
                    st.rerun()
                except Exception as e:
                    st.error(f"失败：{e}")
    users_view = get_users(SCOPED_USER_ID)
    st.dataframe(users_view, width="stretch")
    if CAN_ADMINISTER and not users_view.empty:
        st.subheader("调整用户配额")
        quota_user_idx = st.selectbox("选择用户", users_view.index,
                                      format_func=lambda x: users_view.loc[x, "username"],
                                      key="quota_user_select")
        quota_user = users_view.loc[quota_user_idx]
        revised_quota = st.number_input("新总标准 Token 配额（0=不限制）",
                                        min_value=0,
                                        value=int(quota_user["total_quota"] or 0),
                                        key=f"quota_value_{quota_user['id']}")
        if st.button("保存用户配额", key="save_user_quota"):
            try:
                update_user_quota(int(quota_user["id"]), revised_quota)
                flash(f"已更新 {quota_user['username']} 的标准 Token 配额")
                st.rerun()
            except (PermissionError, ValueError) as e:
                st.error(str(e))
    if ENTERPRISE_MODE and ENTERPRISE_ADMIN:
        st.divider()
        st.subheader("企业角色管理")
        role_users = users_view[
            users_view["phone"].apply(lambda value: bool(normalize_phone(value)))
        ]
        if role_users.empty:
            st.info("没有绑定有效手机号的账号，暂时无法分配管理员角色。")
        else:
            role_user_idx = st.selectbox("选择账号", role_users.index,
                                         format_func=lambda x: role_users.loc[x, "username"],
                                         key="role_user_select")
            role_user = role_users.loc[role_user_idx]
            role_label = "企业管理员" if role_user["role"] == "admin" else "成员"
            role_options = ["成员", "企业管理员"]
            role_value = st.selectbox("角色", role_options, index=role_options.index(role_label),
                                      key="role_value_select")
            if st.button("保存角色", key="save_user_role"):
                try:
                    set_user_role(int(role_user["id"]), "admin" if role_value == "企业管理员" else "member")
                    flash(f"已将 {role_user['username']} 设置为{role_value}")
                    st.rerun()
                except (PermissionError, ValueError) as e:
                    st.error(str(e))

with tabs[1]:
    users_df = get_users(SCOPED_USER_ID)
    if users_df.empty:
        st.info("请先在【用户管理】中新增用户，再回来绑定 Agent")
    else:
        st.subheader("方式一：手工新建 Agent 并绑定到用户")
        sel_user_idx = st.selectbox("归属用户", users_df.index,
                                    format_func=lambda x: users_df.loc[x, "username"])
        sel_user = users_df.loc[sel_user_idx]
        st.info("还没有 API Key？先点下面这个按钮建一个**演示 Agent**（不调用任何平台、不花钱），"
                "配额校验、计费记账和真实调用一模一样，先把流程走通。")
        if st.button("一键创建演示 Agent（不需要 API Key）", key="demo_agent_btn"):
            add_agent(int(sel_user["id"]), "演示Agent", "演示模式（无需 Key）", "DEMO", "demo-echo", 0, "DEMO")
            st.success("演示 Agent 已创建，去【发起调用】页签选它，随便输一句话试试")

        agent_name = st.text_input("Agent 名称")
        platform = st.selectbox("平台", list(PLATFORM_ADAPTER.keys()))
        api_key = st.text_input("API Key", type="password")
        model = st.text_input("模型名称")
        agent_quota = st.number_input("Agent 独立标准 Token 限额（0=不限制）", min_value=0, value=0)
        default_url = PLATFORM_ADAPTER[platform]["chat_url"] or ""
        endpoint = st.text_input("对话接口地址", value=default_url)
        if st.button("绑定 Agent"):
            if not agent_name.strip() or not api_key.strip() or not model.strip():
                st.error("Agent 名称、API Key、模型名称均不能为空")
            elif not endpoint.strip():
                st.error("该平台未内置对话接口地址，请手动填写")
            else:
                add_agent(int(sel_user["id"]), agent_name.strip(), platform, api_key.strip(),
                          model.strip(), int(agent_quota), endpoint.strip())
                st.success("Agent 保存成功（密钥已加密落库）")

        st.divider()
        st.subheader("方式二：从平台直接调用添加（自动拉取可用模型）")
        with st.expander("API Key 是什么？从哪里拿？（点开看）"):
            st.markdown("""
**API Key 就是一串"通行证"**：平台发给你的长字符串（常见形如 `sk-xxxxxxxx`），
程序拿它去调模型，按用量扣你账号里的钱。它不是登录密码，别外传，也不要发给别人。

> 重要：**豆包 App / 网页里的"智能体"搬不进来**。那些智能体没有对外开放的调用接口，
> 也没有对应的 API Key。要在这个系统里用豆包模型，必须去火山方舟（豆包大模型的服务平台）拿 Key。

| 想用哪个 | 去哪拿 Key | 难易 |
| --- | --- | --- |
| **DeepSeek** | `platform.deepseek.com` 登录 → 充值少许 → 「API keys」→ 创建 | 最快，充值几元即可 |
| **豆包（火山方舟）** | 火山引擎控制台 → 火山方舟 → 「API Key 管理」→ 创建长效 API Key | 需要实名+开通方舟 |
| **智谱** | `bigmodel.cn` 登录 → 控制台 → 「API Key」→ 创建 | 较快 |

拿到后：Key 粘到下面输入框；模型名用「从平台拉取」自动带出来，别手打。
            """)
        st.caption("填入平台 API Key 后点拉取，系统调用该平台官方模型列表接口，"
                   "把你这把 Key 实际可用的模型列出来，勾选后一键建成 Agent，不用手打模型名。")
        pull_platform = st.selectbox("平台", list(PLATFORM_ADAPTER.keys()), key="pull_platform")
        pull_key = st.text_input("该平台 API Key（仅本次拉取使用，不落库）", type="password", key="pull_key")
        st.caption(f"将请求：`{PLATFORM_ADAPTER[pull_platform]['models_url']}`　（Key 会自动去掉空格、引号和误带的 Bearer 前缀）")
        col_btn1, col_btn2 = st.columns(2)
        if col_btn1.button("① 从平台拉取模型列表", key="pull_models_btn"):
            with st.spinner(f"正在向 {pull_platform} 查询可用模型..."):
                res = fetch_platform_models(pull_platform, pull_key)
            st.session_state["pull_detail"] = res.get("detail", "")
            if res["ok"]:
                st.session_state["pull_models"] = res["models"]
                st.session_state["pull_res_platform"] = pull_platform
                st.session_state["pull_res_key"] = clean_api_key(pull_key)
                st.success(f"拉取成功，共 {len(res['models'])} 个模型")
            else:
                st.session_state["pull_models"] = []
                st.error(f"拉取失败：{res['msg']}")
                st.caption(f"本次请求：`{PLATFORM_ADAPTER[pull_platform]['models_url']}`　"
                           f"当前平台：**{pull_platform}**。若确认 Key 没问题，先核对平台是否选错，"
                           f"或看下面「平台原始返回」。")
        if col_btn2.button("只测接口连通性（不看 Key 权限）", key="pull_probe_btn"):
            with st.spinner("正在探测三家平台的模型列表接口..."):
                rows = []
                for pl, meta in PLATFORM_ADAPTER.items():
                    r = fetch_platform_models(pl, pull_key)
                    rows.append({"平台": pl, "接口": meta.get("models_url"),
                                 "结果": "成功" if r["ok"] else r["msg"][:60]})
                st.dataframe(pd.DataFrame(rows), width="stretch")

        if st.session_state.get("pull_detail"):
            with st.expander("平台原始返回（排查用，可复制给管理员）"):
                st.code(st.session_state["pull_detail"], language="json")

        with st.expander("拉取不通时的兜底：手动粘贴模型列表"):
            st.caption("到平台控制台把模型 ID 复制出来，每行一个；也可以直接粘贴 /models 接口的整段 JSON。")
            manual_text = st.text_area("模型列表", height=140, key="pull_manual_text",
                                       placeholder="doubao-seed-2-1-lite-260915\ndoubao-seed-2-2-turbo-261215")
            if st.button("解析粘贴内容", key="pull_manual_btn"):
                ms = parse_manual_models(manual_text)
                if ms:
                    st.session_state["pull_models"] = ms
                    st.session_state["pull_res_platform"] = pull_platform
                    st.session_state["pull_res_key"] = clean_api_key(pull_key)
                    st.success(f"已解析 {len(ms)} 个模型，往下勾选即可")
                else:
                    st.error("没解析出模型，请确认每行一个模型 ID")

        pull_models = st.session_state.get("pull_models") or []
        if pull_models:
            pm_df = pd.DataFrame(pull_models)
            if "领域/归属" not in pm_df.columns:
                pm_df["领域/归属"] = ""
            pm_df["能否文字对话"] = [
                "可以" if can_chat(row["模型ID"], row["领域/归属"]) else "不可以（图像/视频/3D/嵌入类）"
                for _, row in pm_df.iterrows()
            ]
            price_now = get_price_table()
            pulled_plat = st.session_state.get("pull_res_platform", pull_platform)
            known = set(price_now[price_now["platform"] == pulled_plat]["model"].astype(str))
            pm_df["单价状态"] = pm_df["模型ID"].apply(
                lambda m: "已配置" if m in known else "未配置（调用按 0 元记账）")
            n_no = int((pm_df["能否文字对话"] != "可以").sum())
            if n_no:
                st.warning(f"本次拉到 {len(pm_df)} 个模型，其中 {n_no} 个是图像 / 视频 / 3D / 嵌入类，"
                           "它们不能用于文字对话，加进来也调不通，建议不要勾。")
            only_chat = st.checkbox("只看能用于文字对话的模型（推荐）", value=True, key="pull_only_chat")
            view_df = pm_df[pm_df["能否文字对话"] == "可以"] if only_chat else pm_df
            st.dataframe(view_df, width="stretch")
            picked = st.multiselect("② 勾选要添加为 Agent 的模型", view_df["模型ID"].tolist(),
                                    default=view_df["模型ID"].tolist()[:3], key="pull_pick")
            pcol1, pcol2 = st.columns(2)
            p_prefix = pcol1.text_input("Agent 名称前缀（可留空，直接以模型名为名）", key="pull_prefix")
            p_quota = pcol2.number_input("每个 Agent 独立限额（0=不限制）", min_value=0,
                                         value=0, key="pull_quota")
            auto_price = st.checkbox("为未配置单价的模型补 0 元单价（之后去【模型单价表】改真实价格）",
                                     value=True, key="pull_auto_price",
                                     disabled=not CAN_ADMINISTER)
            if st.button("③ 添加为 Agent", key="pull_add_btn"):
                if not picked:
                    st.error("至少勾选一个模型")
                else:
                    plat = pulled_plat
                    key_plain = st.session_state.get("pull_res_key", "")
                    ep = PLATFORM_ADAPTER[plat]["chat_url"]
                    existing = get_agents(user_id=SCOPED_USER_ID)
                    existed_names = set()
                    if not existing.empty:
                        existed_names = set(zip(existing["agent_name"].astype(str),
                                                existing["platform"].astype(str)))
                    added = skipped = priced = 0
                    batch_names = set()
                    for m in picked:
                        nm = f"{p_prefix.strip()}{m}" if p_prefix.strip() else m
                        if (nm, plat) in existed_names or (nm, plat) in batch_names:
                            skipped += 1
                            continue
                        add_agent(int(sel_user["id"]), nm, plat, key_plain, m,
                                  int(p_quota), ep)
                        batch_names.add((nm, plat))
                        added += 1
                        if auto_price and ensure_price_row(plat, m):
                            priced += 1
                    msg = f"已添加 {added} 个 Agent"
                    if skipped:
                        msg += f"，跳过 {skipped} 个重复（同平台同名已存在）"
                    if priced:
                        msg += f"，补录 {priced} 条 0 元单价"
                    flash(msg + "。去【发起调用】页签即可使用")
                    st.session_state["pull_models"] = []
                    st.rerun()

        st.divider()
        st.subheader("方式三：从电脑中选择文件批量导入")
        st.caption("支持 CSV / JSON / Excel（.xlsx、.xls）。列名认中英文："
                   "agent_name（名称）、platform（平台）、api_key（密钥）、model（模型）、"
                   "agent_quota（限额）、endpoint（接口地址）、username（归属用户，可留空）。")
        st.download_button("① 下载导入模板 CSV", agent_template_csv(),
                           file_name="agent_import_template.csv", mime="text/csv",
                           key="dl_agent_template")

        up_file = st.file_uploader("② 从电脑选择文件", type=["csv", "json", "xlsx", "xls"],
                                   key="agent_uploader")
        if up_file is not None:
            try:
                raw_df = read_agent_file(up_file.getvalue(), up_file.name)
            except Exception as e:
                st.error(f"文件解析失败：{e}")
            else:
                st.caption(f"已读取 {len(raw_df)} 行，识别到的列：{', '.join(map(str, raw_df.columns))}")
                try:
                    preview_df, errs, valid_cnt = validate_agent_rows(
                        raw_df, int(sel_user["id"]), users_df)
                except Exception as e:
                    st.error(str(e))
                else:
                    show_cols = ["行号", "agent_name", "platform", "model",
                                 "api_key（掩码）", "agent_quota", "endpoint", "归属用户", "校验结果"]
                    st.dataframe(preview_df[show_cols], width="stretch")
                    st.write(f"校验通过 **{valid_cnt}** 条，需跳过 **{len(errs)}** 条")
                    if errs:
                        with st.expander(f"查看 {len(errs)} 条跳过原因"):
                            for e in errs:
                                st.write("· " + e)
                    if valid_cnt > 0 and st.button(f"③ 确认导入这 {valid_cnt} 条 Agent",
                                                   key="do_import_agents"):
                        n = import_agent_rows(preview_df)
                        flash(f"已导入 {n} 条 Agent（密钥已加密落库），去【发起调用】页签即可使用")
                        st.rerun()

        st.divider()
        st.subheader("方式四：选择已绑定的 Agent（查看详情 / 启用停用 / 删除）")
        all_ag = get_agents(user_id=SCOPED_USER_ID)
        if all_ag.empty:
            st.info("当前还没有任何 Agent")
        else:
            pick = st.selectbox(
                "选择已有 Agent",
                all_ag.index,
                format_func=lambda x: (
                    f"#{all_ag.loc[x, 'id']} {all_ag.loc[x, 'agent_name']} "
                    f"（{all_ag.loc[x, 'platform']} / {all_ag.loc[x, 'model']}）"),
                key="pick_existing_agent")
            ag_row = all_ag.loc[pick]
            ag_user = get_user_by_id(int(ag_row["user_id"]))
            st.write(f"**归属用户**：{ag_user['username'] if ag_user is not None else '未知'}")
            st.write(f"**平台 / 模型**：{ag_row['platform']} / `{ag_row['model']}`")
            st.write(f"**接口地址**：{ag_row['endpoint']}")
            st.write(f"**API Key**：`{mask_key(decrypt(ag_row['api_key']))}`")
            st.write(f"**独立标准 Token 限额**：{int(ag_row['agent_quota'] or 0)}（0=不限制）　"
                     f"**累计已用标准 Token**：{sum_agent_used(int(ag_row['id']))}")
            st.write(f"**状态**：{'启用中' if int(ag_row['enabled'] or 0) == 1 else '已停用'}")

            b1, b2 = st.columns(2)
            if b1.button("启用该 Agent" if int(ag_row["enabled"] or 0) == 0 else "停用该 Agent",
                         key="toggle_agent"):
                set_agent_enabled(int(ag_row["id"]), int(ag_row["enabled"] or 0) == 0)
                flash(f"已{'启用' if int(ag_row['enabled'] or 0) == 0 else '停用'} Agent #{ag_row['id']} {ag_row['agent_name']}")
                st.rerun()
            with b2:
                confirm_del = st.checkbox("我确认删除（不可恢复）", key="confirm_del_agent")
                if st.button("删除该 Agent", disabled=not confirm_del, key="do_del_agent"):
                    delete_agent(int(ag_row["id"]))
                    flash(f"已删除 Agent #{ag_row['id']}（历史流水保留，不影响台账）", "warning")
                    st.rerun()

        st.dataframe(get_agents(user_id=SCOPED_USER_ID), width="stretch")

        st.divider()
        st.subheader("方式五：一键清理（去重复 / 去掉不能对话的 Agent）")
        st.caption("从平台批量拉取时容易把同名模型重复加、把图像/视频/嵌入模型也加进来。"
                   "这两类 Agent 不影响流水台账，但会让列表很乱、调用时必报错，可以在这里一键清掉。")
        dup_ids = find_duplicate_agent_ids(SCOPED_USER_ID)
        non_chat_ids = find_non_chat_agent_ids(SCOPED_USER_ID)
        cc1, cc2 = st.columns(2)
        with cc1:
            st.write(f"重复的 Agent：**{len(dup_ids)}** 个（同平台同名同模型，每组保留编号最小的那条）")
            if dup_ids and st.button(f"删除这 {len(dup_ids)} 个重复 Agent", key="del_dup_agents"):
                delete_agents_by_ids(dup_ids)
                flash(f"已删除 {len(dup_ids)} 个重复 Agent", "warning")
                st.rerun()
        with cc2:
            st.write(f"不能文字对话的 Agent：**{len(non_chat_ids)}** 个（图像/视频/3D/嵌入类）")
            if non_chat_ids and st.button(f"删除这 {len(non_chat_ids)} 个不能对话的 Agent",
                                          key="del_nonchat_agents"):
                delete_agents_by_ids(non_chat_ids)
                flash(f"已删除 {len(non_chat_ids)} 个不能用于文字对话的 Agent", "warning")
                st.rerun()

with tabs[2]:
    st.subheader("模型单价与 Token 等价折算")
    st.caption("额度统一按“标准 Token”统计：平台实际 Token × 模型折算倍率，向上取整。"
               "倍率默认 1.0；费用仍按平台返回的实际 Token 和单价计算，修改倍率不会重算历史流水。")
    price_df = get_price_table()
    price_view = price_df.rename(columns={"token_multiplier": "标准Token折算倍率"})
    st.dataframe(price_view, width="stretch")
    st.markdown("修改模型单价与折算倍率：")
    p_platform = st.selectbox("平台", price_df["platform"].unique(), disabled=not CAN_ADMINISTER)
    p_models = price_df[price_df["platform"] == p_platform]["model"].tolist()
    p_model = st.selectbox("模型", p_models, disabled=not CAN_ADMINISTER)
    row = price_df[(price_df["platform"] == p_platform) & (price_df["model"] == p_model)].iloc[0]
    new_in = st.number_input("输入单价（元 / 1k token）", min_value=0.0,
                             value=float(row["price_input"]), step=0.01, format="%.4f",
                             disabled=not CAN_ADMINISTER)
    new_out = st.number_input("输出单价（元 / 1k token）", min_value=0.0,
                              value=float(row["price_output"]), step=0.01, format="%.4f",
                              disabled=not CAN_ADMINISTER)
    new_multiplier = st.number_input("标准 Token 折算倍率", min_value=0.0001,
                                     value=get_token_multiplier(p_platform, p_model),
                                     step=0.1, format="%.4f",
                                     help="实际 Token × 倍率 = 标准 Token；倍率必须大于 0。",
                                     disabled=not CAN_ADMINISTER)
    if st.button("更新单价", disabled=not CAN_ADMINISTER):
        update_price(p_platform, p_model, new_in, new_out, new_multiplier)
        st.success("单价与折算倍率已更新；倍率仅应用于后续调用")

    st.divider()
    st.markdown("新增模型单价（豆包这类新模型拉取后先在这里定价）：")
    st.caption("模型 ID 必须和 Agent 里的模型名一字不差，否则计费找不到单价会按 0 元记账。")
    n_platform = st.selectbox("价格-平台", list(PLATFORM_ADAPTER.keys()),
                              key="price_new_platform", disabled=not CAN_ADMINISTER)
    n_model = st.text_input("价格-模型 ID", key="price_new_model", disabled=not CAN_ADMINISTER)
    ncol1, ncol2, ncol3 = st.columns(3)
    n_in = ncol1.number_input("输入单价（元 / 1k token）", min_value=0.0, value=0.0,
                              step=0.01, format="%.4f", key="price_new_in",
                              disabled=not CAN_ADMINISTER)
    n_out = ncol2.number_input("输出单价（元 / 1k token）", min_value=0.0, value=0.0,
                               step=0.01, format="%.4f", key="price_new_out",
                               disabled=not CAN_ADMINISTER)
    n_multiplier = ncol3.number_input("标准 Token 折算倍率", min_value=0.0001, value=1.0,
                                      step=0.1, format="%.4f", key="price_new_multiplier",
                                      disabled=not CAN_ADMINISTER)
    if st.button("新增 / 覆盖这条单价", key="price_new_btn", disabled=not CAN_ADMINISTER):
        if not n_model.strip():
            st.error("模型 ID 不能为空")
        else:
            if ensure_price_row(n_platform, n_model.strip(), n_in, n_out, n_multiplier):
                flash(f"已新增 {n_platform} / {n_model.strip()} 单价")
            else:
                update_price(n_platform, n_model.strip(), n_in, n_out, n_multiplier)
                flash(f"已覆盖 {n_platform} / {n_model.strip()} 单价与折算倍率")
            st.rerun()

    st.divider()
    st.markdown("批量导入 / 更新单价（一次改多个模型，适合从平台拉了一堆模型之后）")
    st.caption("每行一条：`模型ID,输入单价,输出单价[,标准Token折算倍率]`；单价单位为【元 / 1 千 token】，"
               "倍率可省略（保留已有值，新模型默认为 1.0）。"
               "火山方舟官网价目表写的是“元 / 百万 token”，填进来要除以 1000"
               "（例如 Seed-2.1-pro 输入 6.00 元/M → 填 0.006）。")
    bulk_text = st.text_area("粘贴单价清单", height=150, key="bulk_price_text",
                             placeholder="doubao-seed-2-1-pro-260915,0.006,0.030,1.0\n"
                                         "kimi-k3-1-pro-261024,0.013,0.068",
                             disabled=not CAN_ADMINISTER)
    bulk_plat = st.selectbox("这些模型属于哪个平台", list(PLATFORM_ADAPTER.keys()),
                             key="bulk_price_plat", disabled=not CAN_ADMINISTER)
    if st.button("批量写入单价", key="bulk_price_btn", disabled=not CAN_ADMINISTER):
        rows, errs = [], []
        for i, line in enumerate(bulk_text.splitlines(), 1):
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            parts = [p.strip() for p in re.split(r"[,\t，]", s)]
            if len(parts) < 3:
                errs.append(f"第 {i} 行：至少要有三段（模型ID,输入单价,输出单价）")
                continue
            try:
                pi_val, po_val = float(parts[1]), float(parts[2])
            except ValueError:
                errs.append(f"第 {i} 行：单价不是数字")
                continue
            if pi_val < 0 or po_val < 0:
                errs.append(f"第 {i} 行：单价不能为负数")
                continue
            multiplier = None
            if len(parts) >= 4 and parts[3]:
                try:
                    multiplier = float(parts[3])
                except ValueError:
                    errs.append(f"第 {i} 行：Token 折算倍率不是数字")
                    continue
                if not math.isfinite(multiplier) or multiplier <= 0:
                    errs.append(f"第 {i} 行：Token 折算倍率必须是大于 0 的有限数字")
                    continue
            rows.append((bulk_plat, parts[0], pi_val, po_val, multiplier))
        for e in errs:
            st.warning(e)
        if rows:
            new_cnt = upd_cnt = 0
            for pl, md, pi_val, po_val, multiplier in rows:
                if ensure_price_row(pl, md, pi_val, po_val, multiplier or 1.0):
                    new_cnt += 1
                else:
                    update_price(pl, md, pi_val, po_val, multiplier)
                    upd_cnt += 1
            flash(f"已写入 {len(rows)} 条单价：新增 {new_cnt}，覆盖 {upd_cnt}")
            st.rerun()
        elif not errs:
            st.error("没有解析到任何一行，请检查格式")

with tabs[3]:
    st.subheader("调用测试（自动校验配额 + 实时算费用）")
    st.caption("「提示词」就是你发给模型的那句话或指令，例如：帮我写一封请假条；用三句话解释基坑支护；这段话帮我改正式一点。")
    agents_all = get_agents(user_id=SCOPED_USER_ID)
    if agents_all.empty:
        st.info("请先在【Agent 管理】中绑定 Agent")
    else:
        sel_agent_idx = st.selectbox(
            "选择 Agent",
            agents_all.index,
            format_func=lambda x: f"{agents_all.loc[x, 'agent_name']}（{agents_all.loc[x, 'platform']}）",
        )
        agent = agents_all.loc[sel_agent_idx]
        if not can_chat(str(agent["model"])):
            st.warning("这个 Agent 选的是图像 / 视频 / 嵌入 / 3D 类模型，平台不接受文字对话请求，"
                       "调用一定报错。请换成 doubao-seed、deepseek、qwen、glm、kimi 这类文字对话模型。")
        prompt = st.text_area("输入内容（提示词）", placeholder="例如：帮我写一封请假条，理由是陪孩子体检")
        if st.button("发送调用", key="btn_send_call"):
            if not prompt.strip():
                st.error("内容不能为空")
            else:
                with st.spinner("请求中..."):
                    res = call_agent(agent, prompt)
                if res["ok"]:
                    st.success("调用成功")
                    st.markdown(res["msg"])
                    usage = res["usage"]
                    pt = usage["prompt_tokens"]
                    ct = usage["completion_tokens"]
                    cost = res["cost"]
                    multiplier = get_token_multiplier(agent["platform"], agent["model"])
                    equivalent_pt = equivalent_token_count(pt, multiplier)
                    equivalent_ct = equivalent_token_count(ct, multiplier)
                    insert_record(int(agent["id"]), int(agent["user_id"]), pt, ct,
                                  cost, "success", prompt, res["msg"],
                                  equivalent_pt, equivalent_ct)
                    st.info(f"实际 Token：输入 {pt}、输出 {ct}；标准 Token：输入 {equivalent_pt}、"
                            f"输出 {equivalent_ct}（倍率 {multiplier:g}）；预估费用：{cost:.4f} 元")
                else:
                    st.error(res["msg"])
                    raw = res.get("raw")
                    if raw:
                        with st.expander("查看平台原始返回（排查用）"):
                            st.code(str(raw), language="json")
                    insert_record(int(agent["id"]), int(agent["user_id"]), 0, 0,
                                  0, "fail", prompt, res["msg"])

with tabs[4]:
    st.subheader("查询某人全部 Agent 词元消耗 & 费用汇总")
    users_df = get_users(SCOPED_USER_ID)
    if users_df.empty:
        st.info("请先在【用户管理】中新增用户")
    else:
        sel_q_idx = st.selectbox("选择查询用户", users_df.index,
                                 format_func=lambda x: users_df.loc[x, "username"])
        user = users_df.loc[sel_q_idx]
        col1, col2 = st.columns(2)
        start = col1.date_input("起始日期", value=None)
        end = col2.date_input("结束日期", value=None)
        s_date = start.strftime("%Y-%m-%d") if start else None
        e_date = end.strftime("%Y-%m-%d") if end else None
        if s_date and e_date and s_date > e_date:
            st.warning("起始日期晚于结束日期，已按无日期条件统计")
            s_date = e_date = None

        used = sum_user_used(int(user["id"]))
        summary_df = get_user_agent_summary(int(user["id"]), s_date, e_date)
        sum_cost = summary_df["total_cost"].sum() if not summary_df.empty else 0
        user_quota = int(user["total_quota"] or 0)
        remaining = "不限制" if user_quota == 0 else max(0, user_quota - used)

        c1, c2, c3, c4 = st.columns(4)
        c1.metric("用户标准 Token 配额", "不限制" if user_quota == 0 else user_quota)
        c2.metric("累计已消耗标准 Token", used)
        c3.metric("剩余配额", remaining)
        c4.metric("台账预估总费用", f"{sum_cost:.4f} 元")

        st.subheader("各 Agent 消耗明细（实际 Token、标准 Token 与费用）")
        st.dataframe(summary_df.rename(columns={
            "prompt_sum": "实际输入Token",
            "completion_sum": "实际输出Token",
            "total_token": "实际合计Token",
            "equivalent_prompt_sum": "标准输入Token",
            "equivalent_completion_sum": "标准输出Token",
            "equivalent_total_token": "标准合计Token",
            "total_cost": "预估费用",
        }), width="stretch")

with tabs[5]:
    st.subheader("流水报表导出（带费用）")
    users_df = get_users(SCOPED_USER_ID)
    if users_df.empty:
        st.info("请先在【用户管理】中新增用户")
    else:
        sel_export_idx = st.selectbox("选择导出用户", users_df.index,
                                      format_func=lambda x: users_df.loc[x, "username"])
        user_exp = users_df.loc[sel_export_idx]
        rec_df = get_records_by_user(int(user_exp["id"]))
        st.caption("流水保留平台返回的实际 Token，并附带调用时倍率折算的标准 Token；旧流水按倍率 1.0 兼容。")
        st.dataframe(rec_df, width="stretch")
        st.caption("推荐下载 Excel（.xlsx），双击直接打开不乱码；CSV 已带 UTF-8 BOM，Excel 也能正确识别中文。")
        dcol1, dcol2 = st.columns(2)
        dcol1.download_button("下载 Excel（.xlsx）", df_to_xlsx_bytes(rec_df),
                              file_name=f"token_record_{user_exp['username']}.xlsx",
                              mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                              key="dl_record_xlsx")
        dcol2.download_button("下载 CSV", df_to_csv_bytes(rec_df),
                              file_name=f"token_record_{user_exp['username']}.csv",
                              mime="text/csv", key="dl_record_csv")

with tabs[6]:
    st.subheader("平台账单拉取 & 对账差值对比")
    agents_all = get_agents(user_id=SCOPED_USER_ID)
    if agents_all.empty:
        st.info("请先在【Agent 管理】中绑定 Agent")
    else:
        sel_agent_idx = st.selectbox("选择 Agent（使用该 Agent 的 Key 拉账单）", agents_all.index,
                                     format_func=lambda x: agents_all.loc[x, "agent_name"])
        agent = agents_all.loc[sel_agent_idx]
        platform = agent["platform"]
        api_key = decrypt(agent["api_key"])
        api_key_hash = hashlib.sha256(api_key.encode()).hexdigest()

        if st.button("拉取平台账单"):
            with st.spinner("请求平台账单接口..."):
                bill_res = fetch_platform_bill(platform, api_key)
                if bill_res["ok"]:
                    st.json(bill_res["data"])
                    parsed = parse_bill_balance(platform, bill_res["data"])
                    save_bill_snapshot(platform, api_key_hash, parsed.get("balance"), bill_res["data"])
                    st.info(f"平台解析余额：{parsed}")
                else:
                    st.error(bill_res["msg"])

        st.divider()
        st.markdown("对账对比（阈值：差额绝对值大于 0.5 元标红）")
        # 【修复】按当前 Agent 的 Key 指纹取快照，原版取全局最近一条，会串到别的 Agent
        bill_cache = pd.read_sql(
            "SELECT * FROM platform_bill_cache WHERE api_key_hash = ? ORDER BY fetch_time DESC LIMIT 1",
            db_conn(), params=(api_key_hash,))
        if bill_cache.empty:
            st.info("暂无该 Agent 的账单快照，请先拉取一次账单")
        else:
            snap = bill_cache.iloc[0]
            platform_balance = snap["balance"]
            local_sum = pd.read_sql(
                "SELECT SUM(cost) AS local_sum FROM token_records WHERE agent_id = ?",
                db_conn(), params=(int(agent["id"]),))
            local_cost = float(local_sum.iloc[0]["local_sum"] or 0)
            diff = (platform_balance - local_cost) if platform_balance is not None else None

            compare_df = pd.DataFrame([{
                "平台": platform,
                "账单快照时间": snap["fetch_time"],
                "本地台账预估费用": round(local_cost, 4),
                "平台账单余额": platform_balance,
                "差额（余额-台账）": round(diff, 4) if diff is not None else None,
            }])

            def highlight_diff(val):
                if isinstance(val, float) and abs(val) > 0.5:
                    return "background-color: #ffcccc"
                return ""

            styler = compare_df.style
            apply = getattr(styler, "map", None) or styler.applymap
            st.dataframe(apply(highlight_diff, subset=["差额（余额-台账）"]), width="stretch")

        st.markdown("""
        对账说明：
        - 本地台账：每次调用返回 usage，按【模型单价表】实时计算费用
        - 平台账单：厂商返回余额，部分平台无法直接返回消耗明细
        - 差异来源：重试、流式统计口径、平台调价、四舍五入、活动抵扣
        - 口径提醒：余额是"账面剩余金额"，台账是"累计已花金额"，两者不等值；如需严格对账，请用
          （期初余额 - 当前余额）与 台账累计费用 对比
        """)

with tabs[7]:
    st.subheader("手机号验证码注册 / 登录")
    st.caption("填手机号 → 收验证码 → 验证通过即登录。手机号第一次登录会自动建账号，"
               "配额默认不限制，之后可在【用户管理】里调整。")

    login_id = st.session_state.get("login_user_id")
    if login_id:
        lu = get_user_by_id(int(login_id))
        if lu is not None:
            st.success(f"当前已登录：**{lu['username']}**（{mask_phone(lu.get('phone'))}）　"
                       f"配额 {int(lu['total_quota'])}　最近登录 {lu.get('login_at') or '—'}")
            if st.button("退出登录", key="btn_logout"):
                st.session_state.pop("login_user_id", None)
                flash("已退出登录")
                st.rerun()

    phone_raw = st.text_input("手机号", placeholder="11 位手机号，例如 13800001111", key="reg_phone")
    phone = normalize_phone(phone_raw)
    if phone_raw and not phone:
        st.warning("手机号格式不对：请填 11 位、以 1 开头的手机号")

    cc1, cc2 = st.columns([1, 2])
    if cc1.button("① 发送验证码", key="btn_send_code", disabled=not phone):
        code, err = issue_sms_code(phone)
        if err:
            st.error(err)
        else:
            r = send_sms_code(phone, code)
            st.session_state["sms_notice"] = (bool(r["ok"]), r["msg"])
            st.session_state["sms_shown_code"] = code if r.get("shown") else ""
    with cc2:
        st.caption(f"验证码 {CODE_TTL_MIN} 分钟内有效；同一手机号 {CODE_RESEND_SEC} 秒内不能重复发送。")

    notice = st.session_state.get("sms_notice")
    if notice:
        (st.success if notice[0] else st.error)(notice[1])
    shown_code = st.session_state.get("sms_shown_code")
    if shown_code:
        st.info(f"本次验证码：**{shown_code}**（仅在本机页面显示，用于短信未配置或发送失败时测试）")

    code_in = st.text_input("② 输入验证码（6 位数字）", max_chars=6, key="reg_code")
    if st.button("③ 验证并登录 / 注册", key="btn_login"):
        if not phone:
            st.error("请先填正确的手机号")
        elif not code_in.strip():
            st.error("请填 6 位验证码")
        else:
            ok, msg = check_sms_code(phone, code_in.strip())
            if not ok:
                st.error(msg)
            else:
                exist = find_user_by_phone(phone)
                if exist:
                    login_user_by_id(int(exist[0]))
                    st.session_state["login_user_id"] = int(exist[0])
                    st.session_state.pop("sms_shown_code", None)
                    st.session_state.pop("sms_notice", None)
                    flash(f"登录成功：{exist[1]}（{mask_phone(phone)}）")
                else:
                    new_id, name = register_user_by_phone(phone)
                    st.session_state["login_user_id"] = int(new_id)
                    st.session_state.pop("sms_shown_code", None)
                    st.session_state.pop("sms_notice", None)
                    flash(f"注册并登录成功：{name}（{mask_phone(phone)}），配额默认不限制，可在【用户管理】调整")
                st.rerun()

    st.divider()
    st.subheader("短信服务配置（管理员用）")
    st.caption("默认「本地模拟」——不花钱、立刻能用。要真发到手机：选服务商、填参数、保存，再用测试发送验证一次。")
    with st.expander("打开配置 / 修改", expanded=False):
        cfg = (get_sms_config() if CAN_ADMINISTER else
               {"provider": SMS_PROVIDERS[0], "access_key": "", "access_secret": "",
                "sign_name": "", "template_code": "", "sdk_app_id": "", "region": ""})
        provs = SMS_PROVIDERS
        idx = provs.index(cfg["provider"]) if cfg["provider"] in provs else 0
        sms_prov = st.selectbox("服务商", provs, index=idx, key="sms_prov",
                                disabled=not CAN_ADMINISTER)
        if sms_prov == "阿里云短信":
            st.markdown("""
阿里云短信控制台 → 右上角头像 → AccessKey 管理 → 创建 AccessKey（拿到 Id 和 Secret）；
签名在「短信服务 → 国内消息 → 签名管理」，模板在「模板管理」，
模板正文写成 `您的验证码是 ${code}，5 分钟内有效。`（变量名必须是 `code`）。
            """)
            ak_label, as_label, sign_label = "AccessKeyId", "AccessKeySecret", "短信签名（SignName）"
            tpl_label = "模板 CODE（形如 SMS_123456789）"
            appid_label, reg_label = "腾讯云 SmsSdkAppId（阿里云留空）", "地域（cn-hangzhou）"
        elif sms_prov == "腾讯云短信":
            st.markdown("""
腾讯云短信控制台 →「应用管理」拿 SmsSdkAppId；「密钥管理 → API 密钥管理」拿 SecretId / SecretKey；
签名与模板在「国内短信 → 签名管理 / 正文模板管理」，
模板正文写成 `您的验证码是 {1}，{2} 分钟内有效。`（两个变量依次是验证码、有效期分钟数）。
            """)
            ak_label, as_label, sign_label = "SecretId", "SecretKey", "短信签名（SignName）"
            tpl_label = "模板 ID（形如 1234567）"
            appid_label, reg_label = "SmsSdkAppId", "地域（ap-guangzhou）"
        else:
            ak_label, as_label, sign_label = "AccessKeyId", "AccessKeySecret", "短信签名（SignName）"
            tpl_label = "模板 CODE"
            appid_label, reg_label = "SmsSdkAppId", "地域"
        s_ak = st.text_input(ak_label, value=cfg["access_key"], key="sms_ak",
                             disabled=not CAN_ADMINISTER)
        s_sec = st.text_input(as_label, value=cfg["access_secret"], type="password", key="sms_asec",
                              disabled=not CAN_ADMINISTER)
        s_sign = st.text_input(sign_label, value=cfg["sign_name"], key="sms_sign",
                               disabled=not CAN_ADMINISTER)
        s_tpl = st.text_input(tpl_label, value=cfg["template_code"], key="sms_tpl",
                              disabled=not CAN_ADMINISTER)
        s_appid = st.text_input(appid_label, value=cfg["sdk_app_id"], key="sms_appid",
                                disabled=not CAN_ADMINISTER)
        s_reg = st.text_input(reg_label, value=cfg["region"], key="sms_region",
                              disabled=not CAN_ADMINISTER)
        if st.button("保存短信配置", key="btn_save_sms", disabled=not CAN_ADMINISTER):
            missing = not (s_ak and s_sec and s_sign and s_tpl)
            if sms_prov == "腾讯云短信":
                missing = missing or not s_appid
            if sms_prov != SMS_PROVIDERS[0] and missing:
                st.error("服务商、AccessKey/Secret、签名、模板 这四项必须填完才能真发短信")
            else:
                save_sms_config({"provider": sms_prov, "access_key": s_ak.strip(),
                                 "access_secret": s_sec.strip(), "sign_name": s_sign.strip(),
                                 "template_code": s_tpl.strip(), "sdk_app_id": s_appid.strip(),
                                 "region": s_reg.strip()})
                flash("短信配置已保存（Secret 加密存储，页面不再明文回显）")
                st.rerun()
        st.divider()
        test_phone = st.text_input("测试手机号", key="sms_test_phone",
                                   placeholder="填自己的手机号收一条试试",
                                   disabled=not CAN_ADMINISTER)
        if st.button("测试发送一条验证码", key="btn_test_sms", disabled=not CAN_ADMINISTER):
            tp = normalize_phone(test_phone)
            if not tp:
                st.error("测试手机号格式不对")
            else:
                tcode, terr = issue_sms_code(tp)
                if terr:
                    st.warning(terr)
                else:
                    tr = send_sms_code(tp, tcode)
                    (st.success if tr["ok"] else st.error)(tr["msg"])
                    st.caption(f"本次测试验证码：{tcode}")

    st.divider()
    st.subheader("微信 / QQ 账号")
    st.warning("微信扫码登录：**当前未开通**。微信开放平台的「网站应用」要求**企业或个体户主体** + **已备案域名**"
               "作为授权回调地址，本机 `localhost:8501` 不能当回调地址，个人主体也申请不下来。"
               "所以这里不放二维码——放了也扫不进系统，只会报 redirect_uri 错误。")
    with st.expander("要开通需要准备什么（照着清单准备）"):
        st.markdown("""
1. **主体**：企业或个体工商户营业执照（个人主体无法申请「网站应用」）。
2. **域名**：已完成 ICP 备案；在微信开放平台「网站应用 → 开发设置 → 授权回调域」里填写（只填域名，不带 `http://`、不带端口）。
3. **申请**：`open.weixin.qq.com` → 管理中心 → 创建「网站应用」→ 提交资料 → 审核约 7 个工作日 → 拿到 **AppID / AppSecret**。
4. **回调地址**：例如 `https://你的域名/wx/callback`，必须能从公网访问（不是 localhost，也不能用临时的内网穿透域名）。

备齐后把 AppID、AppSecret、回调域名交给我，我一次把二维码、回调换 openid、绑定本地账号这段做完，
不会先给你半套。用户表已预留 `wx_openid` 字段，接入后不影响现有手机号登录。

QQ 登录同理：`connect.qq.com` 的「网站应用」也要求企业主体 + 备案域名。
        """)

    login_id2 = st.session_state.get("login_user_id")
    if login_id2:
        lu2 = get_user_by_id(int(login_id2))
        if lu2 is not None:
            st.caption("已登录用户可以把微信号 / QQ 号登记到账号里，方便内部核对身份；将来扫码登录开通后可直接关联。")
            bc1, bc2 = st.columns(2)
            wx_val = bc1.text_input("微信号", value=str(lu2.get("wechat_id") or ""), key="bind_wx")
            qq_val = bc2.text_input("QQ 号", value=str(lu2.get("qq") or ""), key="bind_qq")
            if st.button("保存微信 / QQ 号", key="btn_bind_social"):
                bind_social_account(int(login_id2), wx_val, qq_val)
                flash("微信 / QQ 号已登记到该账号")
                st.rerun()
    else:
        st.caption("请先用上面的手机号验证码登录，登录后可在这里登记微信 / QQ 号。")

    st.subheader("通过手机号注册的用户")
    uf = get_users(SCOPED_USER_ID)
    if "phone" not in uf.columns:
        st.caption("当前库还没有手机号字段（重启后会自动补齐）")
    else:
        has_phone = uf[uf["phone"].astype(str).str.strip().replace("nan", "") != ""].copy()
        if has_phone.empty:
            st.caption("还没有通过手机号注册的用户")
        else:
            has_phone["手机号"] = has_phone["phone"].apply(mask_phone)
            show_cols = [c for c in ["id", "username", "手机号", "total_quota", "created_at", "login_at"]
                         if c in has_phone.columns]
            st.dataframe(has_phone[show_cols], width="stretch")

with tabs[8]:
    st.subheader("版本与权限设置")
    st.write(f"当前版本：**{'企业版' if ENTERPRISE_MODE else '个人版'}**")
    st.caption("个人版保留现有多用户操作方式；企业版要求手机号登录，管理员可管理全企业，成员仅能访问自己的账号、Agent 和用量。")
    setup_complete = get_app_setting("enterprise_setup_complete", "0") == "1"
    if not setup_complete:
        st.info("首次启用企业版需要由部署者配置一次性初始化口令，再指定一个已绑定手机号的现有账号作为管理员。")
        st.code("TOKEN_MANAGER_SETUP_KEY=你的高强度一次性口令")
        st.caption("设置环境变量后重启应用。初始化成功后可移除该环境变量；口令不会写入数据库。")
        setup_key = st.text_input("一次性初始化口令", type="password", key="enterprise_setup_key")
        users_for_setup = get_users()
        phone_users = users_for_setup[
            users_for_setup["phone"].apply(lambda value: bool(normalize_phone(value)))
        ] if not users_for_setup.empty else users_for_setup
        if phone_users.empty:
            st.warning("请先在【用户管理】为要设为管理员的账号登记有效手机号。")
        else:
            admin_idx = st.selectbox("指定企业管理员", phone_users.index,
                                     format_func=lambda idx: phone_users.loc[idx, "username"],
                                     key="enterprise_first_admin")
            if st.button("验证口令并启用企业版", key="enterprise_bootstrap"):
                try:
                    bootstrap_enterprise(int(phone_users.loc[admin_idx, "id"]), setup_key)
                    flash("企业版已启用。请使用管理员账号手机号验证码登录。")
                    st.rerun()
                except (PermissionError, ValueError) as e:
                    st.error(str(e))
    elif ENTERPRISE_ADMIN:
        target_mode = "personal" if ENTERPRISE_MODE else "enterprise"
        target_label = "切换到个人版" if ENTERPRISE_MODE else "切换到企业版"
        st.info("企业版角色和数据权限会保留；个人版不执行成员隔离。")
        if st.button(target_label, key="switch_app_mode"):
            try:
                switch_app_mode(target_mode, LOGIN_USER_ID)
                flash(f"已切换到{'个人版' if target_mode == 'personal' else '企业版'}")
                st.rerun()
            except (PermissionError, ValueError) as e:
                st.error(str(e))
        st.caption("企业管理员可在【用户管理 → 企业角色管理】调整成员角色；系统至少保留一名管理员。")
    else:
        st.info("版本切换和角色调整仅限企业管理员。请联系管理员；当前成员数据按账号隔离。")
