"""
===============================================================================
requirements.txt:
fastapi>=0.115.0
uvicorn[standard]>=0.30.0
pydantic>=2.0.0
python-multipart>=0.0.9
psycopg2-binary>=2.9.9

Kurulum ve Çalıştırma:
1. Bağımlılıkları yükleyin:
   pip install fastapi "uvicorn[standard]" pydantic python-multipart psycopg2-binary

2. Geliştirme / Demo Modunda Çalıştırma:
   uvicorn main:app --host 0.0.0.0 --port 8000 --reload

3. Production (Render vb.) Çalıştırma:
   uvicorn main:app --host 0.0.0.0 --port ${PORT:-8000} --workers 1
===============================================================================
"""

import base64
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from email.message import EmailMessage
import hmac
import html
import ipaddress    
import json
import logging
import os
from pathlib import Path
import re
import smtplib
import time
from typing import Any
import urllib.error
import urllib.request
from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent / ".env")
load_dotenv()
from fastapi import BackgroundTasks, FastAPI, HTTPException, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
import psycopg2
from psycopg2.extras import RealDictCursor
from pydantic import BaseModel, Field
from starlette.middleware.base import BaseHTTPMiddleware
import uvicorn

# =============================================================================
# HİBRİT ÇALIŞMA MODU AYARI (KRİTİK)
# - None          -> Demo Modu (Çoklu-Subdomain): Host header'ından tenant okunur.
#                    Örn: cleantexas.chcroot.com -> templates/cleantexas/index.html
# - "cleantexas"  -> Teslimat / Production Modu (Tek-Müşteri): Host KESİNLİKLE
#                    kontrol edilmez, doğrudan templates/cleantexas/index.html çalışır.
# =============================================================================
ACTIVE_TENANT: str | None = None

# =============================================================================
# HİBRİT E-POSTA MOTORU (RESEND API + SMTP FALLBACK) VE İŞLETME HARİTASI
# =============================================================================
RESEND_API_KEY: str = os.getenv("RESEND_API_KEY", "").strip()
RESEND_FROM_EMAIL: str = os.getenv("RESEND_FROM_EMAIL", "info@chcroot.com").strip()

SMTP_SERVER: str = os.getenv("SMTP_SERVER", "smtp.gmail.com").strip()
SMTP_PORT: int = int(os.getenv("SMTP_PORT", "587"))
SMTP_USER: str = os.getenv("SMTP_USER", "").strip()
SMTP_PASS: str = os.getenv("SMTP_PASS", "").strip()

TENANT_EMAILS: dict[str, str] = {
    "leostreeservice": "chcroot55@gmail.com",
    "offdutyjunkremovalllc": "chcroot55@gmail.com",
}

ADMIN_ACCESS_TOKEN: str = "chc2026"
logger = logging.getLogger("lead_backend")

# RAM-cached global sözlükler (Veritabanı yükü yaratmaz)
ip_404_tracker: dict[str, list[float]] = {}
banned_ips: dict[str, float] = {}

# =============================================================================
# DİZİN VE VERİTABANI SABİTLERİ (NeonDB / PostgreSQL)
# =============================================================================
BASE_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = (BASE_DIR / "templates").resolve()
DATABASE_URL: str = os.getenv("DATABASE_URL", "").strip()

TENANT_NAME_PATTERN = re.compile(r"^[a-zA-Z0-9_-]+$")
DB_CONNECT_TIMEOUT_SECONDS = 15


# =============================================================================
# VERİTABANI YARDIMCILARI (Saf psycopg2 + RealDictCursor - Sıfır ORM)
# =============================================================================
def get_db_connection():
    """NeonDB (PostgreSQL) veritabanı bağlantısı döndürür."""
    if not DATABASE_URL:
        raise RuntimeError("DATABASE_URL ortam değişkeni tanımlı değil.")
    return psycopg2.connect(
        DATABASE_URL,
        cursor_factory=RealDictCursor,
        connect_timeout=DB_CONNECT_TIMEOUT_SECONDS,
    )


def init_db() -> None:
    """PostgreSQL üzerinde leads tablosunu ve indeksini oluşturur."""
    conn = get_db_connection()
    try:
        with conn:
            with conn.cursor() as cursor:
                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS leads (
                        id SERIAL PRIMARY KEY,
                        tenant_adi TEXT NOT NULL,
                        isim TEXT NOT NULL,
                        telefon TEXT NOT NULL,
                        hizmet TEXT NOT NULL DEFAULT '',
                        mesaj TEXT NOT NULL DEFAULT '',
                        olusturulma_tarihi TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    );
                    """
                )
                cursor.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_leads_tenant_adi
                    ON leads (tenant_adi);
                    """
                )
    finally:
        conn.close()


# =============================================================================
# UYGULAMA YAŞAM DÖNGÜSÜ (LIFESPAN)
# =============================================================================
@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Uygulama başlangıcında klasör ve veritabanı hazırlıklarını yapar."""
    TEMPLATES_DIR.mkdir(parents=True, exist_ok=True)
    init_db()
    yield


app = FastAPI(
    title="Hibrit Multi-Tenant Yerel İşletme Backend",
    version="1.0.0",
    lifespan=lifespan,
    docs_url=None if ACTIVE_TENANT is not None else "/docs",
    redoc_url=None if ACTIVE_TENANT is not None else "/redoc",
)

# Tüm originlere izin veren CORS yapılandırması
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


class AutoBanMiddleware(BaseHTTPMiddleware):
    """Aşırı 404 taraması yapan IP adreslerini RAM üzerinden geçici olarak banlar."""

    async def dispatch(self, request: Request, call_next):
        # Cloudflare arkasında gerçek istemci IP'sini al
        cf_ip = request.headers.get("CF-Connecting-IP") or request.headers.get("X-Forwarded-For")
        if cf_ip:
            client_ip = cf_ip.split(",")[0].strip()
        else:
            client_ip = request.client.host if request.client else "unknown"

        current_time = time.time()

        # 1. Ban Kontrolü
        if client_ip in banned_ips:
            if current_time < banned_ips[client_ip]:
                return JSONResponse(
                    status_code=403,
                    content={"detail": "IP address temporarily banned."},
                )
            else:
                del banned_ips[client_ip]  # Ban süresi dolmuş, temizle

        # 2. İsteği İşle
        response = await call_next(request)

        # 3. Sadece 404 Hatalarını Yakala
        if response.status_code == 404:
            if client_ip not in ip_404_tracker:
                ip_404_tracker[client_ip] = []

            # Mevcut zamanı ekle ve son 15 saniyeden eski olan kayıtları temizle
            ip_404_tracker[client_ip].append(current_time)
            ip_404_tracker[client_ip] = [
                t for t in ip_404_tracker[client_ip] if current_time - t <= 15
            ]

            # Limit aşımı kontrolü
            if len(ip_404_tracker[client_ip]) >= 50:
                # 5 dakika (300 saniye) banla
                banned_ips[client_ip] = current_time + 300
                del ip_404_tracker[client_ip]  # Tracker'ı temizle ki RAM şişmesin

                return JSONResponse(
                    status_code=403,
                    content={"detail": "IP banned for 5 minutes due to excessive 404 requests."},
                )

        return response


app.add_middleware(AutoBanMiddleware)


# =============================================================================
# TENANT ÇÖZÜMLEME VE GÜVENLİK YARDIMCILARI
# =============================================================================
def _is_ip_address(hostname: str) -> bool:
    """Verilen host değerinin IPv4/IPv6 adresi olup olmadığını kontrol eder."""
    cleaned = hostname.strip("[]")
    try:
        ipaddress.ip_address(cleaned)
        return True
    except ValueError:
        return False


def _validate_tenant_name(tenant: str) -> str:
    """Tenant adını path traversal ve geçersiz karakterlere karşı doğrular."""
    candidate = tenant.strip().lower()
    if not candidate or not TENANT_NAME_PATTERN.fullmatch(candidate):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Geçersiz işletme (tenant) adı.",
        )

    tenant_dir = (TEMPLATES_DIR / candidate).resolve()
    if not tenant_dir.is_relative_to(TEMPLATES_DIR):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Geçersiz tenant dizini.",
        )

    return candidate


def resolve_tenant(request: Request) -> str:
    """
    Aktif tenant'ı belirler:
    - ACTIVE_TENANT bir string ise (Teslimat Modu): Host'a bakmadan doğrudan onu döndürür.
    - ACTIVE_TENANT None ise (Demo Modu): Host header'ından subdomain'i çıkarır.
    """
    if ACTIVE_TENANT is not None:
        return _validate_tenant_name(ACTIVE_TENANT)

    raw_host = request.headers.get("host", "").strip().lower()
    if not raw_host:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Host header bulunamadı.",
        )

    # Port numarasını temizle (IPv6 ve IPv4:port uyumlu)
    if raw_host.startswith("["):
        hostname = raw_host.split("]", 1)[0] + "]"
    else:
        hostname = raw_host.split(":", 1)[0]

    if not hostname or hostname == "localhost" or _is_ip_address(hostname):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Demo modunda geçerli bir subdomain (örn. cleantexas.chcroot.com) gereklidir.",
        )

    parts = [part for part in hostname.split(".") if part]

    # Başta 'www.' varsa ve geride en az bir subdomain+domain kalıyorsa atla
    if len(parts) >= 3 and parts[0] == "www":
        parts = parts[1:]

    # Yerel geliştirme (cleantexas.localhost -> 2 parça) veya canlı domain (cleantexas.chcroot.com -> 3+ parça)
    is_local_subdomain = len(parts) == 2 and parts[1] == "localhost"
    is_public_subdomain = len(parts) >= 3

    if not (is_local_subdomain or is_public_subdomain):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Subdomain tespit edilemedi.",
        )

    return _validate_tenant_name(parts[0])


def get_tenant_dir(tenant: str) -> Path:
    """Doğrulanmış tenant klasörünün mutlak yolunu döndürür."""
    tenant_dir = (TEMPLATES_DIR / tenant).resolve()
    if not tenant_dir.is_relative_to(TEMPLATES_DIR) or not tenant_dir.is_dir():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="İşletme şablonu bulunamadı.",
        )
    return tenant_dir


def resolve_safe_tenant_file(tenant_dir: Path, relative_path: str) -> Path | None:
    """
    Tenant klasörü içindeki bir dosyayı Path Traversal ve gizli dosya erişimine
    karşı koruyarak güvenli şekilde çözümler.
    """
    cleaned = relative_path.lstrip("/").replace("\\", "/")
    if not cleaned:
        return None

    # Gizli dosya/klasör erişimini engelle (.env, .git vb.)
    path_parts = [part for part in cleaned.split("/") if part]
    if any(part.startswith(".") or part in {"..", "."} for part in path_parts):
        return None

    candidate = (tenant_dir / cleaned).resolve()
    if not candidate.is_relative_to(tenant_dir) or not candidate.is_file():
        return None

    return candidate


def _serve_tenant_index(request: Request) -> FileResponse:
    """Aktif tenant'ın index.html dosyasını döndürür."""
    tenant = resolve_tenant(request)
    tenant_dir = get_tenant_dir(tenant)
    index_file = resolve_safe_tenant_file(tenant_dir, "index.html")
    if index_file is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="index.html bulunamadı.",
        )
    return FileResponse(index_file, media_type="text/html; charset=utf-8")


# =============================================================================
# PING / SAĞLIK KONTROLÜ ENDPOINT'İ (Render Uyanık Tutma)
# =============================================================================
@app.api_route("/ping", methods=["GET", "HEAD"], include_in_schema=False)
async def ping() -> JSONResponse:
    """Render ve uptime servisleri için hafif sağlık kontrolü."""
    return JSONResponse(
        content={
            "status": "ok",
            "mode": "production" if ACTIVE_TENANT is not None else "demo",
        }
    )


# =============================================================================
# ARKA PLAN HİBRİT E-POSTA MOTORU & LEAD TOPLAMA API ENDPOINT'İ
# =============================================================================
def _build_lead_email_html(
    tenant: str,
    lead_id: int | None,
    isim: str,
    telefon: str,
    hizmet: str,
    adres: str,
    mesaj: str,
    olusturulma_tarihi: str,
    attachment_count: int,
) -> str:
    """Mobil uyumlu, kurumsal İngilizce HTML lead bildirim şablonu oluşturur."""
    safe_tenant = html.escape(tenant)
    safe_lead_id = html.escape(str(lead_id if lead_id is not None else "N/A"))
    safe_name = html.escape(isim or "Not provided")
    safe_phone = html.escape(telefon or "Not provided")
    safe_tel_href = html.escape(re.sub(r"[^0-9+]", "", telefon or ""))
    safe_service = html.escape(hizmet or "Not specified")
    safe_address = html.escape(adres or "Not provided")
    safe_message = html.escape(mesaj or "No additional message provided.").replace("\n", "<br>")
    safe_date = html.escape(olusturulma_tarihi)
    photos_label = (
        f"{attachment_count} photo{'s' if attachment_count != 1 else ''} attached"
        if attachment_count > 0
        else "No photos attached"
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>New Lead Received</title>
</head>
<body style="margin:0;padding:0;background-color:#f1f5f9;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;color:#0f172a;">
  <table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0" style="background-color:#f1f5f9;padding:28px 14px;">
    <tr>
      <td align="center">
        <table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0" style="max-width:600px;background-color:#ffffff;border-radius:14px;overflow:hidden;box-shadow:0 8px 24px rgba(15,23,42,0.08);border:1px solid #e2e8f0;">
          <tr>
            <td style="background-color:#0f172a;padding:26px 28px;border-bottom:4px solid #cc1c1c;">
              <p style="margin:0 0 6px 0;font-size:11px;font-weight:700;letter-spacing:1.4px;text-transform:uppercase;color:#94a3b8;">
                {safe_tenant} &bull; Lead #{safe_lead_id}
              </p>
              <h1 style="margin:0;font-size:24px;line-height:1.25;font-weight:800;color:#ffffff;">
                New Lead Received
              </h1>
            </td>
          </tr>
          <tr>
            <td style="padding:26px 28px;">
              <table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0" style="border-collapse:collapse;">
                <tr>
                  <td style="padding:12px 0;border-bottom:1px solid #e2e8f0;width:130px;vertical-align:top;font-size:13px;font-weight:700;color:#475569;text-transform:uppercase;letter-spacing:0.5px;">Name</td>
                  <td style="padding:12px 0;border-bottom:1px solid #e2e8f0;font-size:15px;font-weight:600;color:#0f172a;">{safe_name}</td>
                </tr>
                <tr>
                  <td style="padding:12px 0;border-bottom:1px solid #e2e8f0;width:130px;vertical-align:top;font-size:13px;font-weight:700;color:#475569;text-transform:uppercase;letter-spacing:0.5px;">Phone</td>
                  <td style="padding:12px 0;border-bottom:1px solid #e2e8f0;font-size:15px;font-weight:700;">
                    <a href="tel:{safe_tel_href}" style="color:#cc1c1c;text-decoration:none;">{safe_phone}</a>
                  </td>
                </tr>
                <tr>
                  <td style="padding:12px 0;border-bottom:1px solid #e2e8f0;width:130px;vertical-align:top;font-size:13px;font-weight:700;color:#475569;text-transform:uppercase;letter-spacing:0.5px;">Address</td>
                  <td style="padding:12px 0;border-bottom:1px solid #e2e8f0;font-size:15px;color:#0f172a;">{safe_address}</td>
                </tr>
                <tr>
                  <td style="padding:12px 0;border-bottom:1px solid #e2e8f0;width:130px;vertical-align:top;font-size:13px;font-weight:700;color:#475569;text-transform:uppercase;letter-spacing:0.5px;">Service</td>
                  <td style="padding:12px 0;border-bottom:1px solid #e2e8f0;font-size:15px;color:#0f172a;">{safe_service}</td>
                </tr>
                <tr>
                  <td style="padding:12px 0;border-bottom:1px solid #e2e8f0;width:130px;vertical-align:top;font-size:13px;font-weight:700;color:#475569;text-transform:uppercase;letter-spacing:0.5px;">Message</td>
                  <td style="padding:12px 0;border-bottom:1px solid #e2e8f0;font-size:14px;line-height:1.6;color:#334155;">{safe_message}</td>
                </tr>
                <tr>
                  <td style="padding:12px 0;width:130px;vertical-align:top;font-size:13px;font-weight:700;color:#475569;text-transform:uppercase;letter-spacing:0.5px;">Photos</td>
                  <td style="padding:12px 0;font-size:14px;font-weight:600;color:#0f172a;">{html.escape(photos_label)}</td>
                </tr>
              </table>
            </td>
          </tr>
          <tr>
            <td style="background-color:#f8fafc;padding:16px 28px;border-top:1px solid #e2e8f0;font-size:12px;color:#64748b;">
              Submitted at {safe_date} (UTC)
            </td>
          </tr>
        </table>
      </td>
    </tr>
  </table>
</body>
</html>"""


def _send_via_resend(
    recipient_email: str,
    tenant: str,
    html_content: str,
    attachments: list[dict[str, Any]] | None,
) -> None:
    """Resend API üzerinden HTML şablonunu ve RAM'deki base64 eklentilerini gönderir."""
    tenant_id = (tenant or ACTIVE_TENANT or "").strip().lower()
    if tenant_id and TENANT_NAME_PATTERN.fullmatch(tenant_id):
        from_email = f"{tenant_id}@chcroot.com"
    else:
        from_email = "info@chcroot.com"

    resend_payload: dict[str, Any] = {
        "from": from_email,
        "to": [recipient_email],
        "subject": "New Lead Received",
        "html": html_content,
    }
    if attachments:
        encoded_attachments = [
            {
                "filename": f"photo_{i}.jpg",
                "content": base64.b64encode(att["data"]).decode("utf-8"),
            }
            for i, att in enumerate(attachments, start=1)
            if att.get("data")
        ]
        if encoded_attachments:
            resend_payload["attachments"] = encoded_attachments

    payload = json.dumps(resend_payload).encode("utf-8")

    req = urllib.request.Request(
        url="https://api.resend.com/emails",
        data=payload,
        headers={
            "Authorization": f"Bearer {RESEND_API_KEY}",
            "Content-Type": "application/json",
            "User-Agent": "LeadEngine/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            resp.read()
    except (urllib.error.HTTPError, urllib.error.URLError, Exception) as exc:
        logger.warning("Resend API e-postası gönderilemedi (%s): %s", tenant, exc)


def send_lead_email_task(
    recipient_email: str,
    tenant: str,
    lead_id: int | None,
    isim: str,
    telefon: str,
    hizmet: str,
    adres: str,
    mesaj: str,
    olusturulma_tarihi: str,
    attachments: list[dict[str, Any]] | None = None,
) -> None:
    """
    Hibrit Mail Motoru (Öncelik SMTP -> Canlı Sunucu Resend):
    1. SMTP_USER ve SMTP_PASS tanımlıysa EmailMessage + add_alternative(HTML) + add_attachment ile gönderir.
    2. SMTP tanımlı değilse (veya başarısız olup RESEND_API_KEY varsa) Resend API üzerinden HTML + base64 eklerle gönderir.
    3. Hiçbiri tanımlı değilse sessizce pass geçer.
    """
    attachment_list = [att for att in (attachments or []) if att.get("data")]
    html_content = _build_lead_email_html(
        tenant=tenant,
        lead_id=lead_id,
        isim=isim,
        telefon=telefon,
        hizmet=hizmet,
        adres=adres,
        mesaj=mesaj,
        olusturulma_tarihi=olusturulma_tarihi,
        attachment_count=len(attachment_list),
    )
    plain_fallback = "\n".join(
        [
            "New Lead Received",
            f"Lead ID : #{lead_id}",
            f"Tenant  : {tenant}",
            f"Name    : {isim}",
            f"Phone   : {telefon}",
            f"Address : {adres or 'Not provided'}",
            f"Service : {hizmet or 'Not specified'}",
            f"Date    : {olusturulma_tarihi}",
            f"Message : {mesaj or 'No message'}",
        ]
    )

    if SMTP_USER and SMTP_PASS:
        msg = EmailMessage()
        msg["Subject"] = "New Lead Received"
        msg["From"] = SMTP_USER
        msg["To"] = recipient_email
        msg.set_content(plain_fallback)
        msg.add_alternative(html_content, subtype="html")

        for i, att in enumerate(attachment_list, start=1):
            msg.add_attachment(
                att["data"],
                maintype="image",
                subtype="jpeg",
                filename=f"photo_{i}.jpg",
            )

        try:
            if SMTP_PORT == 465:
                with smtplib.SMTP_SSL(SMTP_SERVER, SMTP_PORT, timeout=15) as server:
                    server.login(SMTP_USER, SMTP_PASS)
                    server.send_message(msg)
            else:
                with smtplib.SMTP(SMTP_SERVER, SMTP_PORT, timeout=15) as server:
                    server.ehlo()
                    server.starttls()
                    server.ehlo()
                    server.login(SMTP_USER, SMTP_PASS)
                    server.send_message(msg)
            return
        except Exception as exc:
            logger.warning("SMTP lead e-postası gönderilemedi (%s): %s", tenant, exc)
            if RESEND_API_KEY:
                _send_via_resend(recipient_email, tenant, html_content, attachment_list)

    elif RESEND_API_KEY:
        _send_via_resend(recipient_email, tenant, html_content, attachment_list)

    else:
        pass


class LeadPayload(BaseModel):
    """Frontend'den raw JSON olarak gelen müşteri teklif formu şeması."""

    name: str = Field(..., min_length=1)
    phone: str = Field(..., min_length=1)
    service: str = Field(default="")
    address: str = Field(default="")
    message: str = Field(default="")


def _extract_json_data(data: dict[str, Any]) -> tuple[str, str, str, str, str]:
    """JSON gövdesinden büyük/küçük harf duyarsız şekilde alanları güvenli okur."""
    isim = str(data.get("name") or data.get("Name") or "").strip()
    telefon = str(data.get("phone") or data.get("Phone") or "").strip()
    hizmet = str(data.get("service") or data.get("Service") or "").strip()
    address = str(data.get("address") or data.get("Address") or "").strip()
    raw_message = str(data.get("message") or data.get("Message") or "").strip()
    return isim, telefon, hizmet, address, raw_message


async def _extract_form_data(form: Any) -> tuple[str, str, str, str, str, list[dict[str, Any]]]:
    """Multipart/form-data gövdesinden metin alanlarını ve RAM içi dosya eklerini ayrıştırır."""
    def _field_str(*keys: str) -> str:
        for key in keys:
            val = form.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        return ""

    isim = _field_str("name", "Name")
    telefon = _field_str("phone", "Phone")
    hizmet = _field_str("service", "Service")
    address = _field_str("address", "Address")
    raw_message = _field_str("message", "Message")

    attachments: list[dict[str, Any]] = []
    candidate_files = list(form.getlist("files")) if hasattr(form, "getlist") else []
    if not candidate_files and hasattr(form, "multi_items"):
        candidate_files = [
            value
            for _, value in form.multi_items()
            if hasattr(value, "read") and getattr(value, "filename", None)
        ]

    for file in candidate_files:
        if not hasattr(file, "read") or not getattr(file, "filename", None):
            continue
        file_data = await file.read()
        if file_data:
            attachments.append(
                {
                    "filename": file.filename,
                    "data": file_data,
                    "content_type": getattr(file, "content_type", None) or "image/jpeg",
                }
            )

    return isim, telefon, hizmet, address, raw_message, attachments


@app.post("/api/lead", status_code=status.HTTP_201_CREATED)
async def create_lead(
    request: Request,
    background_tasks: BackgroundTasks,
) -> JSONResponse:
    """
    Müşteri formundan application/json veya multipart/form-data olarak gelen
    (name, phone, service, address, message, files) bilgilerini ayrıştırır;
    Host header'ından veya ACTIVE_TENANT'tan çözümlenen tenant bilgisiyle leads tablosuna kaydeder
    ve tanımlıysa arka planda modern HTML e-posta (+ RAM ekleri) bildirimini tetikler.
    """
    tenant = resolve_tenant(request)
    content_type = (request.headers.get("content-type") or "").lower()

    isim = ""
    telefon = ""
    hizmet = ""
    address = ""
    raw_message = ""
    attachments: list[dict[str, Any]] = []

    if "application/json" in content_type:
        try:
            data = await request.json()
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Geçersiz JSON verisi.",
            ) from exc
        if not isinstance(data, dict):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="JSON gövdesi bir nesne olmalıdır.",
            )
        isim, telefon, hizmet, address, raw_message = _extract_json_data(data)

    elif "multipart/form-data" in content_type or "application/x-www-form-urlencoded" in content_type:
        try:
            form = await request.form()
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Geçersiz form verisi.",
            ) from exc
        isim, telefon, hizmet, address, raw_message, attachments = await _extract_form_data(form)

    else:
        try:
            data = await request.json()
            if not isinstance(data, dict):
                raise ValueError("JSON gövdesi nesne değil.")
            isim, telefon, hizmet, address, raw_message = _extract_json_data(data)
        except Exception:
            try:
                form = await request.form()
            except Exception as exc:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Desteklenmeyen veya geçersiz istek gövdesi.",
                ) from exc
            isim, telefon, hizmet, address, raw_message, attachments = await _extract_form_data(form)

    if address:
        db_mesaj = f"Address: {address}\n\nMessage: {raw_message}"
    else:
        db_mesaj = raw_message

    if not isim:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="'name' alanı zorunludur.",
        )
    if not telefon:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="'phone' alanı zorunludur.",
        )

    olusturulma_tarihi_dt = datetime.now(timezone.utc)
    olusturulma_tarihi = olusturulma_tarihi_dt.isoformat()

    try:
        conn = get_db_connection()
        try:
            with conn:
                with conn.cursor() as cursor:
                    cursor.execute(
                        """
                        INSERT INTO leads (tenant_adi, isim, telefon, hizmet, mesaj, olusturulma_tarihi)
                        VALUES (%s, %s, %s, %s, %s, %s)
                        RETURNING id;
                        """,
                        (tenant, isim, telefon, hizmet, db_mesaj, olusturulma_tarihi_dt),
                    )
                    inserted = cursor.fetchone()
                    lead_id = inserted["id"] if inserted else None
        finally:
            conn.close()
    except (psycopg2.Error, RuntimeError) as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Lead veritabanına kaydedilemedi.",
        ) from exc

    recipient_email = TENANT_EMAILS.get(tenant) or SMTP_USER or "chcroot55@gmail.com"
    if recipient_email:
        background_tasks.add_task(
            send_lead_email_task,
            recipient_email=recipient_email,
            tenant=tenant,
            lead_id=lead_id,
            isim=isim,
            telefon=telefon,
            hizmet=hizmet,
            adres=address,
            mesaj=raw_message,
            olusturulma_tarihi=olusturulma_tarihi,
            attachments=attachments,
        )

    return JSONResponse(
        status_code=status.HTTP_201_CREATED,
        content={
            "success": True,
            "message": "Talebiniz başarıyla alındı.",
            "lead_id": lead_id,
            "tenant_adi": tenant,
        },
    )


# =============================================================================
# GİZLİ ADMIN DASHBOARD ENDPOINT'İ (/admin/leads?token=...)
# =============================================================================
@app.get("/admin/leads", response_class=HTMLResponse, include_in_schema=False)
async def admin_leads_dashboard(request: Request, token: str = "") -> HTMLResponse:
    """
    Gizli token doğrulaması sonrası aktif tenant'a ait müşteri taleplerini
    Tailwind CSS ile biçimlendirilmiş şık bir HTML tablosu olarak döndürür.
    """
    if not token or not hmac.compare_digest(token, ADMIN_ACCESS_TOKEN):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Erişim reddedildi: Geçersiz veya eksik token.",
        )

    tenant = resolve_tenant(request)

    try:
        conn = get_db_connection()
        try:
            with conn:
                with conn.cursor() as cursor:
                    cursor.execute(
                        """
                        SELECT id, tenant_adi, isim, telefon, hizmet, mesaj, olusturulma_tarihi
                        FROM leads
                        WHERE tenant_adi = %s
                        ORDER BY id DESC;
                        """,
                        (tenant,),
                    )
                    rows = cursor.fetchall()
        finally:
            conn.close()
    except (psycopg2.Error, RuntimeError) as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Talepler veritabanından okunamadı.",
        ) from exc

    safe_tenant = html.escape(tenant)
    total_leads = len(rows)

    if rows:
        desktop_rows_html = []
        mobile_cards_html = []
        for row in rows:
            lead_id = html.escape(str(row["id"]))
            isim = html.escape(row["isim"] or "")
            telefon = html.escape(row["telefon"] or "")
            tel_href = html.escape(re.sub(r"[^0-9+]", "", row["telefon"] or ""))
            hizmet = html.escape(row["hizmet"] or "Not specified")
            mesaj = html.escape(row["mesaj"] or "-")
            raw_tarih = row["olusturulma_tarihi"]
            if isinstance(raw_tarih, datetime):
                tarih_str = raw_tarih.strftime("%Y-%m-%d %H:%M:%S")
            else:
                tarih_str = str(raw_tarih or "")[:19].replace("T", " ")
            tarih = html.escape(tarih_str)

            desktop_rows_html.append(
                f"""
                <tr class="border-b border-slate-100 hover:bg-emerald-50/40 transition-colors">
                  <td class="px-4 py-3.5 text-xs font-mono font-semibold text-slate-500">#{lead_id}</td>
                  <td class="px-4 py-3.5 font-semibold text-slate-900">{isim}</td>
                  <td class="px-4 py-3.5 whitespace-nowrap">
                    <a href="tel:{tel_href}" class="inline-flex items-center gap-1.5 rounded-lg bg-emerald-50 px-2.5 py-1 text-xs font-semibold text-emerald-800 hover:bg-emerald-100">
                      {telefon}
                    </a>
                  </td>
                  <td class="px-4 py-3.5">
                    <span class="inline-block rounded-full bg-slate-100 px-2.5 py-1 text-xs font-medium text-slate-700">{hizmet}</span>
                  </td>
                  <td class="px-4 py-3.5 max-w-md text-sm text-slate-600">{mesaj}</td>
                  <td class="px-4 py-3.5 whitespace-nowrap text-xs font-mono text-slate-500">{tarih} UTC</td>
                </tr>
                """
            )

            mobile_cards_html.append(
                f"""
                <div class="rounded-2xl border border-slate-200 bg-white p-4 shadow-xs">
                  <div class="flex items-center justify-between gap-2 border-b border-slate-100 pb-2.5">
                    <span class="font-semibold text-slate-900">{isim}</span>
                    <span class="text-xs font-mono font-semibold text-slate-400">#{lead_id}</span>
                  </div>
                  <div class="mt-3 space-y-2 text-sm">
                    <div class="flex items-center justify-between gap-2">
                      <span class="text-xs font-medium text-slate-500">Phone</span>
                      <a href="tel:{tel_href}" class="font-semibold text-emerald-700 underline">{telefon}</a>
                    </div>
                    <div class="flex items-center justify-between gap-2">
                      <span class="text-xs font-medium text-slate-500">Service Requested</span>
                      <span class="rounded-full bg-slate-100 px-2.5 py-0.5 text-xs font-medium text-slate-700">{hizmet}</span>
                    </div>
                    <div class="pt-1">
                      <span class="block text-xs font-medium text-slate-500">Message</span>
                      <p class="mt-1 rounded-xl bg-slate-50 p-2.5 text-xs leading-relaxed text-slate-700">{mesaj}</p>
                    </div>
                    <div class="pt-1 text-right text-[11px] font-mono text-slate-400">{tarih} UTC</div>
                  </div>
                </div>
                """
            )

        rows_markup = "".join(desktop_rows_html)
        cards_markup = "".join(mobile_cards_html)
        content_markup = f"""
        <div class="hidden md:block overflow-hidden rounded-2xl border border-slate-200 bg-white shadow-sm">
          <div class="overflow-x-auto">
            <table class="w-full text-left border-collapse">
              <thead>
                <tr class="border-b border-slate-200 bg-slate-50/80 text-xs font-semibold uppercase tracking-wider text-slate-500">
                  <th class="px-4 py-3.5">ID</th>
                  <th class="px-4 py-3.5">Name</th>
                  <th class="px-4 py-3.5">Phone</th>
                  <th class="px-4 py-3.5">Service Requested</th>
                  <th class="px-4 py-3.5">Message</th>
                  <th class="px-4 py-3.5">Date / Time</th>
                </tr>
              </thead>
              <tbody>
                {rows_markup}
              </tbody>
            </table>
          </div>
        </div>
        <div class="space-y-3 md:hidden">
          {cards_markup}
        </div>
        """
    else:
        content_markup = """
        <div class="rounded-2xl border border-dashed border-slate-300 bg-white p-12 text-center shadow-xs">
          <p class="text-base font-semibold text-slate-700">No leads found for this property yet.</p>
          <p class="mt-1 text-sm text-slate-500">New inquiries submitted through your website quote form will appear here automatically.</p>
        </div>
        """

    html_content = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Lead Management Dashboard | {safe_tenant}</title>
  <script src="https://cdn.jsdelivr.net/npm/@tailwindcss/browser@4"></script>
</head>
<body class="min-h-screen bg-slate-100 text-slate-800 antialiased">
  <header class="border-b border-slate-200 bg-emerald-950 text-white shadow-sm">
    <div class="mx-auto flex max-w-6xl flex-wrap items-center justify-between gap-4 px-4 py-5 sm:px-6">
      <div>
        <span class="inline-block rounded-full bg-emerald-800/80 px-2.5 py-0.5 text-[11px] font-semibold uppercase tracking-wider text-emerald-200">
          Admin Portal
        </span>
        <h1 class="mt-1 text-xl font-bold tracking-tight sm:text-2xl">
          {safe_tenant} &mdash; Lead Management Dashboard
        </h1>
      </div>
      <div class="flex items-center gap-3">
        <div class="rounded-xl border border-emerald-800 bg-emerald-900/70 px-4 py-2 text-right">
          <span class="block text-[11px] uppercase tracking-wider text-emerald-300">Total Leads</span>
          <span class="text-lg font-bold text-white">{total_leads}</span>
        </div>
        <a href="/" class="rounded-xl bg-white/10 px-4 py-2.5 text-xs font-semibold text-white transition hover:bg-white/20">
          Back to Website
        </a>
      </div>
    </div>
  </header>

  <main class="mx-auto max-w-6xl px-4 py-8 sm:px-6">
    {content_markup}
  </main>
</body>
</html>"""

    return HTMLResponse(content=html_content, status_code=status.HTTP_200_OK)


# =============================================================================
# ANA SAYFA VE DİNAMİK STATİK DOSYA SUNUMU
# =============================================================================
@app.get("/", include_in_schema=False)
@app.get("/index.html", include_in_schema=False)
async def serve_index(request: Request) -> FileResponse:
    """Aktif tenant'ın ana sayfasını (index.html) döndürür."""
    return _serve_tenant_index(request)


@app.get("/static/{file_path:path}", include_in_schema=False)
async def serve_tenant_static_prefix(request: Request, file_path: str) -> FileResponse:
    """
    /static/... yolundan istenen CSS, JS, görsel vb. dosyaları aktif tenant'ın
    templates/<tenant>/static/... (yoksa templates/<tenant>/...) dizininden sunar.
    """
    tenant = resolve_tenant(request)
    tenant_dir = get_tenant_dir(tenant)

    target_file = resolve_safe_tenant_file(tenant_dir, f"static/{file_path}")
    if target_file is None:
        target_file = resolve_safe_tenant_file(tenant_dir, file_path)

    if target_file is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Statik dosya bulunamadı.",
        )

    return FileResponse(target_file)


@app.get("/{file_path:path}", include_in_schema=False)
async def serve_tenant_asset(request: Request, file_path: str) -> FileResponse:
    """
    HTML içinde göreceli veya kök dizin üzerinden çağrılan tüm statik varlıkları
    (style.css, css/main.css, js/app.js, images/logo.png, favicon.ico vb.)
    aktif tenant'ın klasöründen dinamik olarak sunar.
    """
    # API yoluna yanlış HTTP metoduyla gelinirse statik dosya gibi davranma
    if file_path == "api" or file_path.startswith("api/"):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Endpoint bulunamadı.",
        )

    tenant = resolve_tenant(request)
    tenant_dir = get_tenant_dir(tenant)

    target_file = resolve_safe_tenant_file(tenant_dir, file_path)
    if target_file is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Dosya bulunamadı.",
        )

    return FileResponse(target_file)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8000"))
    uvicorn.run("main:app", host="0.0.0.0", port=port, reload=False)
