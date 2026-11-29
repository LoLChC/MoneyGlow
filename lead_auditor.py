import concurrent.futures
import csv
import json
import os
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, asdict
from typing import List, Optional, Tuple


# ==============================================================================
# YAPILANDIRMA AYARLARI
# ==============================================================================
GOOGLE_PLACES_API_KEY = os.getenv("GOOGLE_PLACES_API_KEY", "").strip()

TARGET_QUERIES = [
    "mobile auto detailing in Katy TX",
    "junk removal in Clearwater FL",
    "pressure washing in Wilmington NC",
    "tree service in Marietta GA",
]

MIN_RATING = 4.0          # Sadece iyi hizmet veren aktif işletmeler
MIN_REVIEWS = 10          # En az 10 yorumu olan (para kazanan) işletmeler
MAX_WORKERS = 12          # Eşzamanlı site tarama sayısı
REQUEST_TIMEOUT = 8       # Saniye cinsinden zaman aşımı
OUTPUT_CSV = "leads_prioritized.csv"
INPUT_CSV_FALLBACK = "manual_leads.csv"  # API key yoksa buradan okur

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/128.0.0.0 Safari/537.36"
)

SOCIAL_OR_FREE_DOMAINS = (
    "facebook.com",
    "instagram.com",
    "linktr.ee",
    "yelp.com",
    "nextdoor.com",
    "tiktok.com",
    "twitter.com",
    "x.com",
    "youtube.com",
    "wixsite.com",
    "weebly.com",
    "blogspot.com",
    "wordpress.com",
    "squarespace.com",
    "business.site",  # Kapatılan Google Business siteleri
)

PARKED_KEYWORDS = (
    "domain is for sale",
    "buy this domain",
    "this domain may be for sale",
    "hugedomains",
    "godaddy",
    "namecheap",
    "sedoparking",
    "parked free",
    "coming soon",
    "under construction",
    "site is currently unavailable",
    "account suspended",
    "index of /",
    "default web site page",
)


@dataclass
class BusinessLead:
    priority: int
    status: str
    reason: str
    name: str
    phone: str
    rating: float
    reviews: int
    address: str
    website: str
    query: str


# ==============================================================================
# 1. GOOGLE PLACES API (NEW) İLE İŞLETME ÇEKME
# ==============================================================================
def fetch_places_from_google(query: str, api_key: str) -> List[BusinessLead]:
    url = "https://places.googleapis.com/v1/places:searchText"
    headers = {
        "Content-Type": "application/json",
        "X-Goog-Api-Key": api_key,
        "X-Goog-FieldMask": (
            "places.displayName,places.formattedAddress,"
            "places.nationalPhoneNumber,places.rating,"
            "places.userRatingCount,places.websiteUri,nextPageToken"
        ),
    }

    leads: List[BusinessLead] = []
    page_token: Optional[str] = None

    for _ in range(3):  # Sorgu başına en fazla 60 sonuç (3 sayfa x 20)
        payload = {"textQuery": query, "pageSize": 20}
        if page_token:
            payload["pageToken"] = page_token

        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )

        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="ignore")
            print(f"[API HATA] '{query}' sorgusunda HTTP {e.code}: {err_body}")
            break
        except Exception as e:
            print(f"[BAĞLANTI HATA] '{query}': {e}")
            break

        for place in data.get("places", []):
            rating = float(place.get("rating", 0.0))
            reviews = int(place.get("userRatingCount", 0))

            if rating < MIN_RATING or reviews < MIN_REVIEWS:
                continue

            name = place.get("displayName", {}).get("text", "Bilinmeyen İşletme")
            phone = place.get("nationalPhoneNumber", "")
            address = place.get("formattedAddress", "")
            website = place.get("websiteUri", "").strip()

            leads.append(
                BusinessLead(
                    priority=99,
                    status="PENDING",
                    reason="",
                    name=name,
                    phone=phone,
                    rating=rating,
                    reviews=reviews,
                    address=address,
                    website=website,
                    query=query,
                )
            )

        page_token = data.get("nextPageToken")
        if not page_token:
            break
        time.sleep(1.5)

    return leads


def load_leads_from_csv(filepath: str) -> List[BusinessLead]:
    leads: List[BusinessLead] = []
    if not os.path.exists(filepath):
        return leads

    with open(filepath, mode="r", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        for row in reader:
            leads.append(
                BusinessLead(
                    priority=99,
                    status="PENDING",
                    reason="",
                    name=row.get("name", "").strip(),
                    phone=row.get("phone", "").strip(),
                    rating=float(row.get("rating") or 0),
                    reviews=int(row.get("reviews") or 0),
                    address=row.get("address", "").strip(),
                    website=row.get("website", "").strip(),
                    query=row.get("query", "manual_csv").strip(),
                )
            )
    return leads


# ==============================================================================
# 2. WEB SİTESİ DENETİM MOTORU (KAPALI / SAHTE / ESKİ TESPİTİ)
# ==============================================================================
def normalize_url(url: str) -> str:
    if not url.startswith(("http://", "https://")):
        return "https://" + url
    return url


def fetch_html(url: str, verify_ssl: bool) -> Tuple[int, str, str]:
    ctx = ssl.create_default_context()
    if not verify_ssl:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE

    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT, context=ctx) as resp:
        final_url = resp.geturl()
        status_code = resp.getcode()
        raw_bytes = resp.read(250_000)  # İlk 250 KB yeterli
        html = raw_bytes.decode("utf-8", errors="ignore")
        return status_code, final_url, html


def audit_single_lead(lead: BusinessLead) -> BusinessLead:
    # 1. Hiç web sitesi yok -> EN YÜKSEK ÖNCELİK
    if not lead.website:
        lead.priority = 1
        lead.status = "NO_WEBSITE"
        lead.reason = "Google profilinde web sitesi yok (Dogrudan hedef)"
        return lead

    url = normalize_url(lead.website)
    parsed = urllib.parse.urlparse(url)
    domain = parsed.netloc.lower()

    # 2. Sosyal medya veya ücretsiz alt alan adı -> YÜKSEK ÖNCELİK
    if any(bad in domain for bad in SOCIAL_OR_FREE_DOMAINS):
        lead.priority = 3
        lead.status = "SOCIAL_OR_FREE_SITE"
        lead.reason = f"Kendi domaini yok, yonlendirme adresi: {domain}"
        return lead

    # 3. Bağlantı ve SSL kontrolü
    ssl_broken = False
    try:
        status_code, final_url, html = fetch_html(url, verify_ssl=True)
    except ssl.SSLError:
        ssl_broken = True
        try:
            status_code, final_url, html = fetch_html(url, verify_ssl=False)
        except Exception as e:
            lead.priority = 2
            lead.status = "DEAD_AND_SSL_ERROR"
            lead.reason = f"SSL hatasi ve site acilmiyor ({type(e).__name__})"
            return lead
    except urllib.error.HTTPError as e:
        lead.priority = 2
        lead.status = "HTTP_ERROR"
        lead.reason = f"Site hata veriyor: HTTP {e.code}"
        return lead
    except Exception as e:
        # HTTPS başarısızsa düz HTTP dene
        if url.startswith("https://"):
            http_url = "http://" + url[len("https://"):]
            try:
                status_code, final_url, html = fetch_html(http_url, verify_ssl=False)
                ssl_broken = True
            except Exception as e2:
                lead.priority = 2
                lead.status = "DEAD_SITE"
                lead.reason = f"Site tamamen kapali/erisilemiyor ({type(e2).__name__})"
                return lead
        else:
            lead.priority = 2
            lead.status = "DEAD_SITE"
            lead.reason = f"Site tamamen kapali/erisilemiyor ({type(e).__name__})"
            return lead

    # Yönlendirme sonrası sosyal medyaya mı düştü?
    final_domain = urllib.parse.urlparse(final_url).netloc.lower()
    if any(bad in final_domain for bad in SOCIAL_OR_FREE_DOMAINS):
        lead.priority = 3
        lead.status = "REDIRECTS_TO_SOCIAL"
        lead.reason = f"Domain sosyal medyaya yonleniyor: {final_domain}"
        return lead

    if status_code >= 400:
        lead.priority = 2
        lead.status = "HTTP_ERROR"
        lead.reason = f"HTTP {status_code} hatasi donuyor"
        return lead

    html_lower = html.lower()
    text_only = re.sub(r"<[^>]+>", " ", html_lower)
    text_only = re.sub(r"\s+", " ", text_only).strip()

    # 4. Park edilmiş domain veya boş şablon kontrolü
    for kw in PARKED_KEYWORDS:
        if kw in text_only:
            lead.priority = 4
            lead.status = "PARKED_OR_PLACEHOLDER"
            lead.reason = f"Park edilmis veya yapim asamasinda sayfa ('{kw}')"
            return lead

    if len(text_only) < 250:
        lead.priority = 4
        lead.status = "EMPTY_SHELL"
        lead.reason = f"Icerik neredeyse bos ({len(text_only)} karakter)"
        return lead

    # 5. Kalite / Eskilik / Dönüşüm Eksikliği Denetimi
    issues: List[str] = []

    if ssl_broken or not final_url.startswith("https://"):
        issues.append("HTTPS/SSL yok (Guvenli degil uyarisi)")

    if 'name="viewport"' not in html_lower and "name='viewport'" not in html_lower:
        issues.append("Mobil uyumlu degil (viewport etiketi yok)")

    has_form = "<form" in html_lower
    has_tel = "tel:" in html_lower
    if not has_form:
        issues.append("Teklif/iletisim formu (<form>) yok")
    if not has_tel:
        issues.append("Tiklanabilir arama butonu (tel:) yok")

    # Eski copyright yılı kontrolü (2015 - 2022)
    old_years = re.findall(r"(?:©|copyright)\s*(201[5-9]|202[0-2])\b", text_only)
    if old_years and "2025" not in text_only and "2026" not in text_only:
        issues.append(f"Eski telif yili ({old_years[0]})")

    if issues:
        lead.priority = 5
        lead.status = "OUTDATED_OR_WEAK"
        lead.reason = " | ".join(issues)
        return lead

    # Tüm kontrolleri geçti -> Satış için zor hedef, elenecek
    lead.priority = 99
    lead.status = "GOOD_WEBSITE"
    lead.reason = "Modern ve aktif web sitesi mevcut"
    return lead


# ==============================================================================
# 3. ANA ÇALIŞTIRICI VE RAPORLAMA
# ==============================================================================
def main() -> None:
    raw_leads: List[BusinessLead] = []

    if GOOGLE_PLACES_API_KEY:
        print(f"[*] Google Places API ile {len(TARGET_QUERIES)} sorgu taraniyor...")
        for q in TARGET_QUERIES:
            found = fetch_places_from_google(q, GOOGLE_PLACES_API_KEY)
            print(f"    -> '{q}': {len(found)} aktif isletme bulundu.")
            raw_leads.extend(found)
    else:
        print("[!] GOOGLE_PLACES_API_KEY tanimli degil.")
        print(f"[*] '{INPUT_CSV_FALLBACK}' dosyasi kontrol ediliyor...")
        raw_leads = load_leads_from_csv(INPUT_CSV_FALLBACK)
        if not raw_leads:
            # İlk çalıştırmada örnek CSV şablonu oluştur
            with open(INPUT_CSV_FALLBACK, "w", newline="", encoding="utf-8") as f:
                writer = csv.writer(f)
                writer.writerow(["name", "phone", "rating", "reviews", "address", "website", "query"])
                writer.writerow([
                    "Sample Detailing LLC",
                    "+1 281-555-0199",
                    "4.9",
                    "42",
                    "Katy, TX",
                    "",
                    "mobile auto detailing in Katy TX",
                ])
            print(
                f"[!] Ornek '{INPUT_CSV_FALLBACK}' olusturuldu. "
                "Ya GOOGLE_PLACES_API_KEY ayarlayin ya da bu CSV'yi doldurup tekrar calistirin."
            )
            return

    # Tekrar eden işletmeleri (isim + telefon bazlı) temizle
    unique_map = {}
    for item in raw_leads:
        key = (item.name.lower(), item.phone)
        if key not in unique_map:
            unique_map[key] = item
    unique_leads = list(unique_map.values())

    print(f"[*] Toplam {len(unique_leads)} benzersiz isletme denetleniyor...")

    audited_leads: List[BusinessLead] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        futures = [executor.submit(audit_single_lead, lead) for lead in unique_leads]
        for future in concurrent.futures.as_completed(futures):
            audited_leads.append(future.result())

    # İyi sitesi olanları (priority == 99) ele, kalanları öncelik ve yorum sayısına göre sırala
    actionable_leads = [l for l in audited_leads if l.priority < 99]
    actionable_leads.sort(key=lambda x: (x.priority, -x.reviews))

    with open(OUTPUT_CSV, mode="w", newline="", encoding="utf-8-sig") as f:
        fieldnames = [
            "priority",
            "status",
            "reason",
            "name",
            "phone",
            "rating",
            "reviews",
            "address",
            "website",
            "query",
        ]
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for lead in actionable_leads:
            writer.writerow(asdict(lead))

    print("\n" + "=" * 60)
    print(f"[TAMAMLANDI] Toplam Taranan: {len(unique_leads)}")
    print(f"[HEDEF LISTE] Satisa Uygun Lead Sayisi: {len(actionable_leads)}")
    print(f"[CIKTI DOSYASI] {OUTPUT_CSV}")
    print("=" * 60)

    # Özet dağılım
    summary = {}
    for l in actionable_leads:
        summary[l.status] = summary.get(l.status, 0) + 1
    for status, count in sorted(summary.items()):
        print(f"  - {status}: {count} isletme")


if __name__ == "__main__":
    main()