from pathlib import Path
import environ

BASE_DIR = Path(__file__).resolve().parent.parent

env = environ.Env(
    DEBUG=(bool, False),
    OFFICE_RADIUS_METERS=(int, 100),
)
environ.Env.read_env(BASE_DIR / '.env')

SECRET_KEY = env('SECRET_KEY', default='django-insecure-dev-key-change-in-production')
DEBUG = env('DEBUG')
# 開發時接受所有來源（含 ngrok），上線前改成實際網域
if DEBUG:
    ALLOWED_HOSTS = ['*']
    CSRF_TRUSTED_ORIGINS = [
        'http://localhost:8000',
        'http://127.0.0.1:8000',
        'https://*.ngrok-free.app',
        'https://*.ngrok-free.dev',
        'https://*.railway.app',
    ]
else:
    ALLOWED_HOSTS = env.list('ALLOWED_HOSTS', default=['localhost', '127.0.0.1'])
    CSRF_TRUSTED_ORIGINS = env.list('CSRF_TRUSTED_ORIGINS', default=[])

    # ── Production HTTPS 安全設定 ──────────────────────────
    # Railway 在 load balancer 層做 SSL termination，需信任 X-Forwarded-Proto
    SECURE_PROXY_SSL_HEADER      = ('HTTP_X_FORWARDED_PROTO', 'https')
    SECURE_SSL_REDIRECT          = True          # HTTP → HTTPS 自動跳轉
    SESSION_COOKIE_SECURE        = True          # Session cookie 只走 HTTPS
    CSRF_COOKIE_SECURE           = True          # CSRF cookie 只走 HTTPS
    SECURE_HSTS_SECONDS          = 31536000      # 1 年，告知瀏覽器只信任 HTTPS
    SECURE_HSTS_INCLUDE_SUBDOMAINS = True
    SECURE_HSTS_PRELOAD          = True
    SECURE_CONTENT_TYPE_NOSNIFF  = True          # 防止 MIME type sniffing
    X_FRAME_OPTIONS              = 'DENY'        # 禁止 iframe 嵌入（防點擊劫持）

# Django 預設是 same-origin，跨網域請求一律不帶 Referer。地圖圖磚
# （OSM、CARTO）就是靠 Referer 認出是哪個網站在用的 —— 沒有的話 OSM 當成
# 不明的 app 直接封鎖、CARTO 蓋上 API KEY REQUIRED 浮水印，整張地圖壞掉。
#
# strict-origin-when-cross-origin 只送出網域本身，不送路徑也不送查詢字串，
# 所以 /dashboard/salary/?employee=3 這種帶員工資訊的網址不會外流；
# 降級成 http 時則完全不送。這也是 Chrome／Firefox 自己的預設值。
SECURE_REFERRER_POLICY = 'strict-origin-when-cross-origin'

INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'attendance',
    'reports',
]

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'whitenoise.middleware.WhiteNoiseMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'attendance.middleware.IdleSessionTimeoutMiddleware',
    'attendance.middleware.MaintenanceModeMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

ROOT_URLCONF = 'checkin_system.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [BASE_DIR / 'templates'],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
                'attendance.context_processors.user_permissions',
                'attendance.context_processors.maintenance_banner',
            ],
        },
    },
]

WSGI_APPLICATION = 'checkin_system.wsgi.application'

import dj_database_url, os
_db = dj_database_url.config(conn_max_age=600)
if _db:
    DATABASES = {'default': _db}
else:
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.sqlite3',
            'NAME': BASE_DIR / 'db.sqlite3',
        }
    }

AUTH_PASSWORD_VALIDATORS = [
    {'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator'},
    {'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator'},
    {'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator'},
    {'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator'},
]

LANGUAGE_CODE = 'zh-hant'
TIME_ZONE = 'Asia/Taipei'
USE_I18N = True
USE_TZ = True

STATIC_URL = 'static/'
STATIC_ROOT = BASE_DIR / 'staticfiles'
STATICFILES_DIRS = [BASE_DIR / 'static']
STORAGES = {
    "staticfiles": {
        "BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage",
    },
}

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

# Cache：使用資料庫，避免程式重啟後遺忘「已提醒」狀態
CACHES = {
    'default': {
        'BACKEND': 'django.core.cache.backends.db.DatabaseCache',
        'LOCATION': 'django_cache',
    }
}

LOGIN_URL = '/accounts/login/'
LOGIN_REDIRECT_URL = '/dashboard/'
LOGOUT_REDIRECT_URL = '/accounts/login/'

# LINE Bot
LINE_CHANNEL_SECRET = env('LINE_CHANNEL_SECRET', default='')
LINE_CHANNEL_ACCESS_TOKEN = env('LINE_CHANNEL_ACCESS_TOKEN', default='')
LINE_BOT_BASIC_ID = env('LINE_BOT_BASIC_ID', default='')

# 公司 GPS 設定
OFFICE_LAT = env.float('OFFICE_LAT', default=0.0)
OFFICE_LNG = env.float('OFFICE_LNG', default=0.0)
OFFICE_RADIUS_METERS = env('OFFICE_RADIUS_METERS')

# RFID API Key
RFID_API_KEY = env('RFID_API_KEY', default='')

MANAGER_LINE_USER_ID = env('MANAGER_LINE_USER_ID', default='')
RICHMENU_DELIVERY = env('RICHMENU_DELIVERY', default='')
RICHMENU_STAFF = env('RICHMENU_STAFF', default='')

ORS_API_KEY = env('ORS_API_KEY', default='')

LIFF_DELIVERY_ID       = env('LIFF_DELIVERY_ID', default='')
LIFF_DELIVERY_ROUTE_ID = env('LIFF_DELIVERY_ROUTE_ID', default='')
LIFF_OVERTIME_ID       = env('LIFF_OVERTIME_ID', default='')
LIFF_HOLIDAY_ID        = env('LIFF_HOLIDAY_ID', default='')

# 系統對外網址（用於 LINE push 連結）
SITE_URL = env('SITE_URL', default='http://localhost:8000')

# GPS 同意書版本號：條款改版時請遞增，員工將被要求重新同意
GPS_CONSENT_VERSION = 'v1.0'

# 排班：一例一休統計門檻
# 週日為公司公休（例假），自動成立；員工每週需在週一~週六排定的「休息日（一休）」天數
SCHEDULE_WEEKDAY_REST_REQUIRED = env.int('SCHEDULE_WEEKDAY_REST_REQUIRED', default=1)
# 同一天休假人數達此門檻即在請假月曆標示「人力吃緊」
SCHEDULE_MANPOWER_WARN_THRESHOLD = env.int('SCHEDULE_MANPOWER_WARN_THRESHOLD', default=2)

# 管理後台閒置多久自動登出（秒）。有操作就會重新計時。
ADMIN_SESSION_IDLE_SECONDS = env.int('ADMIN_SESSION_IDLE_SECONDS', default=1800)
SESSION_SAVE_EVERY_REQUEST = True          # 每次請求都更新效期，才是「閒置」而非「固定時效」
SESSION_COOKIE_AGE = ADMIN_SESSION_IDLE_SECONDS   # 瀏覽器端的保險

# 加班申請期限：某個月的加班，可以申請到「次月幾號」為止（含當天）。
# 預設 5 —— 10 號發薪，留五天給審核與結算。過期的要老闆開補申請窗口。
OVERTIME_FILING_DEADLINE_DAY = env.int('OVERTIME_FILING_DEADLINE_DAY', default=5)
# 超過這個分鐘數才能申請加成（不含等於，所以 30 分整不算）。
# 門檻以下的時數仍照 ×1 計入底薪 —— 有加班事實就有給付義務，
# 門檻只決定「值不值得走申請與審核流程」，不是不給錢。
# 與 OVERTIME_GRACE_SECONDS 是兩回事：那個是下班 10 分鐘內不計入工時。
OVERTIME_MIN_MINUTES = env.int('OVERTIME_MIN_MINUTES', default=30)

# 國定假日調移（§37）：核准後最多可以挪幾個月。期限限制的是「挪多遠」，
# 不是「過期作廢」—— 指定日一定在期限內，日子一到義務就結束。
HOLIDAY_SHIFT_MONTHS = env.int('HOLIDAY_SHIFT_MONTHS', default=2)

# 每月漏打卡次數上限，超過即在後台標紅
MISSED_PUNCH_MONTHLY_LIMIT = env.int('MISSED_PUNCH_MONTHLY_LIMIT', default=5)
# 送貨到站的允許範圍（公尺）
DELIVERY_ARRIVAL_METERS = env.int('DELIVERY_ARRIVAL_METERS', default=500)
# GPS 誤差超過這個數字就視為定位不可信，提示員工重新定位而非判定距離過遠
GPS_MAX_ACCURACY_METERS = env.int('GPS_MAX_ACCURACY_METERS', default=200)


